"""Module G2: FastAPI Local Control & Review Dashboard."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select

from job_engine.applier import CompliantAutoApplier
from job_engine.browser_bridge import ChromeBridge, check_cdp_endpoint
from job_engine.config import AppConfig, load_config
from job_engine.db import (
    Application,
    ApplicationStatus,
    Company,
    Database,
    HRContact,
    HumanInterventionItem,
    HumanQueueStatus,
    Job,
    JobStatus,
    OutreachEmail,
    OutreachStatus,
    utcnow,
)
from job_engine.hr_finder import is_contact_sendable
from job_engine.mailer import GmailClient, evaluate_send_gates
from job_engine.orchestrator import PipelineOrchestrator
from job_engine.reporter import generate_daily_report

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


def create_dashboard_app(config: AppConfig | None = None) -> FastAPI:
    cfg = config or load_config()
    db = Database(cfg.database_url)
    cfg.screenshots_dir.mkdir(parents=True, exist_ok=True)
    cfg.reports_dir.mkdir(parents=True, exist_ok=True)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await db.init_db()
        yield
        await db.close()

    app = FastAPI(title="Job & Outreach Engine Dashboard", lifespan=lifespan)
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    app.mount(
        "/screenshots",
        StaticFiles(directory=str(cfg.screenshots_dir)),
        name="screenshots",
    )

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "candidate_name": cfg.profile.personal.full_name,
                "outreach_mode": cfg.outreach.sending.mode,
                "review_mode": cfg.rules.application.review_before_submit,
            },
        )

    @app.get("/api/overview")
    async def api_overview() -> dict[str, Any]:
        async with db.session() as sess:
            jobs = (
                await sess.execute(select(Job).order_by(Job.discovered_at.desc()).limit(100))
            ).scalars().all()
            apps = (
                await sess.execute(
                    select(Application, Job)
                    .join(Job, Application.job_id == Job.id)
                    .order_by(Application.created_at.desc())
                    .limit(100)
                )
            ).all()
            contacts = (
                await sess.execute(
                    select(HRContact).order_by(HRContact.discovered_at.desc()).limit(100)
                )
            ).scalars().all()
            emails = (
                await sess.execute(
                    select(OutreachEmail).order_by(OutreachEmail.created_at.desc()).limit(100)
                )
            ).scalars().all()
            human_items = (
                await sess.execute(
                    select(HumanInterventionItem)
                    .order_by(HumanInterventionItem.created_at.desc())
                    .limit(100)
                )
            ).scalars().all()
            total_sent, total_bounced, bounce_rate = await db.compute_bounce_stats(sess)
            paused_flag = await db.get_state(sess, "outreach_paused", "false")
            pause_reason = await db.get_state(sess, "outreach_pause_reason", "")

        def _shot_url(raw: str) -> str:
            if not raw:
                return ""
            return f"/screenshots/{Path(raw).name}"

        return {
            "kpis": {
                "jobs_total": len(jobs),
                "matched": sum(1 for j in jobs if j.status == JobStatus.MATCHED.value),
                "applied": sum(1 for j in jobs if j.status == JobStatus.APPLIED.value),
                "queued_review": sum(
                    1 for a, _ in apps if a.status == ApplicationStatus.QUEUED_REVIEW.value
                ),
                "needs_human": sum(
                    1 for h in human_items if h.status == HumanQueueStatus.OPEN.value
                ),
                "verified_hrs": sum(1 for c in contacts if is_contact_sendable(c)),
                "emails_sent": total_sent,
                "emails_bounced": total_bounced,
                "bounce_rate": round(bounce_rate * 100.0, 2),
                "outreach_paused": paused_flag == "true",
                "pause_reason": pause_reason,
            },
            "jobs": [
                {
                    "id": j.id,
                    "company_name": j.company_name,
                    "company_domain": j.company_domain,
                    "role_title": j.role_title,
                    "source_name": j.source_name,
                    "location": j.location,
                    "fit_score": j.fit_score,
                    "matched_resume_id": j.matched_resume_id,
                    "fit_rationale": j.fit_rationale,
                    "status": j.status,
                    "skip_reason": j.skip_reason,
                    "apply_url": j.apply_url,
                }
                for j in jobs
            ],
            "applications": [
                {
                    "id": a.id,
                    "job_id": j.id,
                    "company_name": j.company_name,
                    "role_title": j.role_title,
                    "resume_id": a.resume_id,
                    "status": a.status,
                    "answers": json.loads(a.answers_json or "{}"),
                    "screenshot_url": _shot_url(a.screenshot_path),
                    "human_reason": a.human_reason,
                }
                for a, j in apps
            ],
            "human_queue": [
                {
                    "id": h.id,
                    "entity_type": h.entity_type,
                    "source_name": h.source_name,
                    "blocker_type": h.blocker_type,
                    "reason": h.reason,
                    "url": h.url,
                    "screenshot_url": _shot_url(h.screenshot_path),
                    "status": h.status,
                }
                for h in human_items
            ],
            "contacts": [
                {
                    "id": c.id,
                    "full_name": c.full_name,
                    "title": c.title,
                    "email": c.email,
                    "company_domain": c.company_domain,
                    "source": c.source,
                    "verification_status": c.verification_status,
                    "is_active_thread": c.is_active_thread,
                }
                for c in contacts
            ],
            "emails": [
                {
                    "id": e.id,
                    "recipient_email": e.recipient_email,
                    "subject": e.subject,
                    "body_text": e.body_text,
                    "status": e.status,
                    "sequence_step": e.sequence_step,
                    "scheduled_for": e.scheduled_for.isoformat() if e.scheduled_for else None,
                    "sent_at": e.sent_at.isoformat() if e.sent_at else None,
                }
                for e in emails
            ],
        }

    @app.post("/api/applications/{app_id}/approve")
    async def api_approve_application(app_id: int) -> dict[str, Any]:
        async with db.session() as sess:
            app_row = await sess.get(Application, app_id)
            if app_row is None:
                raise HTTPException(status_code=404, detail="Application not found.")
            job = await sess.get(Job, app_row.job_id)
            if job is None:
                raise HTTPException(status_code=404, detail="Parent job not found.")

            cdp = await check_cdp_endpoint(cfg.env.chrome_cdp_url)
            if not cdp["reachable"]:
                raise HTTPException(
                    status_code=503,
                    detail="Chrome CDP is unreachable; open Chrome with remote debugging to submit.",
                )

            applier = CompliantAutoApplier(cfg, db)
            async with ChromeBridge(cfg) as bridge:
                page = await bridge.open_url(job.apply_url or job.canonical_url)
                resume_cfg = applier._get_resume_cfg(app_row.resume_id)
                updated = await applier._submit_opened_page(
                    sess=sess,
                    bridge=bridge,
                    page=page,
                    job=job,
                    resume_cfg=resume_cfg,
                    resume_pdf=Path(app_row.resume_path),
                    answers=json.loads(app_row.answers_json or "{}"),
                    existing_app=app_row,
                )
                return {"status": updated.status, "application_id": updated.id}

    @app.post("/api/applications/{app_id}/reject")
    async def api_reject_application(app_id: int) -> dict[str, Any]:
        async with db.session() as sess:
            app_row = await sess.get(Application, app_id)
            if app_row is None:
                raise HTTPException(status_code=404, detail="Application not found.")
            app_row.status = ApplicationStatus.REJECTED_BY_USER.value
            job = await sess.get(Job, app_row.job_id)
            if job is not None:
                job.status = JobStatus.SKIPPED_LOW_FIT.value
                job.skip_reason = "Rejected by user in review dashboard."
            return {"status": app_row.status}

    @app.post("/api/human-queue/{item_id}/resolve")
    async def api_resolve_human_item(item_id: int) -> dict[str, Any]:
        async with db.session() as sess:
            item = await sess.get(HumanInterventionItem, item_id)
            if item is None:
                raise HTTPException(status_code=404, detail="Human queue item not found.")
            item.status = HumanQueueStatus.RESOLVED.value
            item.resolved_at = utcnow()
            return {"status": item.status}

    @app.post("/api/outreach/{email_id}/approve-draft")
    async def api_approve_draft(email_id: int) -> dict[str, Any]:
        async with db.session() as sess:
            email_row = await sess.get(OutreachEmail, email_id)
            if email_row is None:
                raise HTTPException(status_code=404, detail="Outreach email not found.")
            contact = await sess.get(HRContact, email_row.hr_contact_id)
            if contact is None:
                raise HTTPException(status_code=404, detail="HR contact not found.")

            decision = await evaluate_send_gates(
                sess=sess,
                db=db,
                config=cfg,
                hr_contact=contact,
                ignore_company_thread_id=contact.id,
            )
            if not decision.allowed:
                raise HTTPException(status_code=409, detail=decision.reason)

            gmail = GmailClient(cfg)
            attachment = Path(email_row.attachment_path) if email_row.attachment_path else None
            sent_res = gmail.send_message(
                recipient_email=email_row.recipient_email,
                subject=email_row.subject,
                body_text=email_row.body_text,
                thread_id=email_row.gmail_thread_id or None,
                attachment_path=attachment,
            )
            now = utcnow()
            email_row.gmail_message_id = str(sent_res.get("id") or "")
            email_row.gmail_thread_id = str(sent_res.get("threadId") or email_row.gmail_thread_id)
            email_row.status = OutreachStatus.SENT.value
            email_row.sent_at = now
            company = await sess.get(Company, email_row.company_id)
            if company:
                company.last_contacted_at = now
            return {"status": email_row.status, "message_id": email_row.gmail_message_id}

    @app.post("/api/outreach/reset-circuit-breaker")
    async def api_reset_circuit_breaker() -> dict[str, Any]:
        async with db.session() as sess:
            await db.set_state(sess, "outreach_paused", "false")
            await db.set_state(sess, "outreach_pause_reason", "")
            await db.log_action(sess, stage="outreach", message="Bounce circuit breaker manually reset.")
        return {"outreach_paused": False}

    @app.post("/api/report/generate")
    async def api_generate_report() -> dict[str, Any]:
        report_path, content = await generate_daily_report(cfg, db)
        return {"report_path": str(report_path), "markdown": content}

    @app.post("/api/pipeline/run-draft")
    async def api_run_draft() -> dict[str, Any]:
        orch = PipelineOrchestrator(cfg, db)
        return await orch.run_all(mode="draft")

    return app
