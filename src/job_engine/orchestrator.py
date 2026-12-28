"""Pipeline Orchestrator coordinating Discovery, Matching, Applying, HR Outreach & Reports."""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import select

from job_engine.applier import CompliantAutoApplier
from job_engine.browser_bridge import ChromeBridge, check_cdp_endpoint
from job_engine.config import AppConfig
from job_engine.db import Database, HRContact, Job, JobStatus, OutreachEmail
from job_engine.hr_finder import HRContactFinder, is_contact_sendable
from job_engine.mailer import OutreachEngine
from job_engine.matcher import JobMatcher
from job_engine.reporter import generate_daily_report
from job_engine.scraper import JobDiscoveryService

logger = logging.getLogger(__name__)


class PipelineOrchestrator:
    def __init__(self, config: AppConfig, db: Database) -> None:
        self.config = config
        self.db = db
        self.discovery = JobDiscoveryService(config, db)
        self.matcher = JobMatcher(config)
        self.applier = CompliantAutoApplier(config, db)
        self.hr_finder = HRContactFinder(config, db)
        self.mailer = OutreachEngine(config, db)

    async def match_discovered_jobs(self, allow_missing_pdf: bool = False) -> dict[str, Any]:
        """Score all DISCOVERED jobs against all configured resumes and apply fit gates."""
        summary = {"scored": 0, "matched": 0, "skipped": 0}
        async with self.db.session() as sess:
            jobs = (
                await sess.execute(select(Job).where(Job.status == JobStatus.DISCOVERED.value))
            ).scalars().all()
            for job in jobs:
                result = self.matcher.score_job(
                    role_title=job.role_title,
                    jd_text=job.jd_text,
                    location=job.location,
                    remote_type=job.remote_type,
                    yoe_min=job.yoe_min,
                    yoe_max=job.yoe_max,
                    allow_missing_pdf=allow_missing_pdf,
                )
                summary["scored"] += 1
                job.fit_score = result.best_score
                job.matched_resume_id = result.best_resume_id
                job.fit_rationale = result.rationale
                job.score_breakdown_json = json.dumps(
                    [
                        {
                            "resume_id": d.resume_id,
                            "score": d.total_score,
                            "skills": d.skill_score,
                            "exp": d.experience_score,
                            "loc": d.location_score,
                            "proj": d.project_score,
                        }
                        for d in result.all_details
                    ]
                )
                if result.passed:
                    job.status = JobStatus.MATCHED.value
                    summary["matched"] += 1
                else:
                    job.status = result.skip_status
                    job.skip_reason = result.skip_reason
                    summary["skipped"] += 1
        return summary

    async def run_discovery(
        self,
        source_filter: str | None = None,
        limit: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        await self.db.init_db()
        cdp_status = await check_cdp_endpoint(self.config.env.chrome_cdp_url)
        disc_summary: dict[str, Any] = {"chrome_connected": bool(cdp_status["reachable"])}

        if cdp_status["reachable"]:
            async with ChromeBridge(self.config) as bridge:
                tab_res = await self.discovery.discover_from_chrome(
                    bridge, source_filter=source_filter, limit=limit
                )
                disc_summary.update(tab_res)
        else:
            disc_summary["warning"] = (
                f"Chrome CDP not reachable at {self.config.env.chrome_cdp_url}; "
                "scoring any existing DISCOVERED jobs only."
            )

        match_summary = await self.match_discovered_jobs(allow_missing_pdf=dry_run)
        disc_summary["matching"] = match_summary
        return disc_summary

    async def run_apply(
        self,
        mode: str = "draft",
        limit: int | None = None,
    ) -> dict[str, Any]:
        await self.db.init_db()
        review_override = True if mode == "draft" else False
        max_apps = limit or self.config.rules.application.max_applications_per_run
        summary = {"processed": 0, "submitted": 0, "queued_review": 0, "needs_human": 0, "warning": ""}

        cdp_status = await check_cdp_endpoint(self.config.env.chrome_cdp_url)
        if not cdp_status["reachable"]:
            summary["warning"] = f"Chrome CDP unreachable at {self.config.env.chrome_cdp_url}."
            return summary

        async with ChromeBridge(self.config) as bridge:
            async with self.db.session() as sess:
                jobs = (
                    await sess.execute(
                        select(Job)
                        .where(Job.status == JobStatus.MATCHED.value)
                        .order_by(Job.fit_score.desc())
                        .limit(max_apps)
                    )
                ).scalars().all()
                for job in jobs:
                    app = await self.applier.apply_to_job(
                        sess,
                        bridge,
                        job,
                        review_before_submit_override=review_override,
                    )
                    if app is None:
                        continue
                    summary["processed"] += 1
                    if app.status == "SUBMITTED":
                        summary["submitted"] += 1
                    elif app.status == "QUEUED_REVIEW":
                        summary["queued_review"] += 1
                    elif app.status == "NEEDS_HUMAN":
                        summary["needs_human"] += 1

        return summary

    async def run_outreach(self, mode: str = "draft") -> dict[str, Any]:
        await self.db.init_db()
        sending_mode = "draft_only" if mode == "draft" else "auto_send"
        summary: dict[str, Any] = {
            "contacts_discovered": 0,
            "contacts_verified": 0,
            "emails_processed": 0,
            "drafted": 0,
            "sent": 0,
            "queued": 0,
            "quarantined": 0,
            "sync": {},
            "followups": {},
        }

        cdp_status = await check_cdp_endpoint(self.config.env.chrome_cdp_url)
        bridge: ChromeBridge | None = None
        if cdp_status["reachable"] and self.config.rules.hr_discovery.enable_linkedin_search:
            bridge = ChromeBridge(self.config)
            await bridge.connect()

        try:
            async with self.db.session() as sess:
                # 1. Sync Gmail replies & bounces
                summary["sync"] = await self.mailer.sync_replies_and_bounces(sess)

                # 2. Discover & verify HR contacts for high-fit jobs
                eligible_jobs = (
                    await sess.execute(
                        select(Job)
                        .where(
                            Job.status.in_(
                                (
                                    JobStatus.MATCHED.value,
                                    JobStatus.QUEUED_REVIEW.value,
                                    JobStatus.APPLIED.value,
                                )
                            ),
                            Job.fit_score >= self.config.rules.hr_discovery.min_fit_score_for_hr,
                        )
                        .order_by(Job.fit_score.desc())
                    )
                ).scalars().all()

                for job in eligible_jobs:
                    contacts = await self.hr_finder.discover_and_verify_for_job(
                        sess, job, bridge=bridge
                    )
                    summary["contacts_discovered"] += len(contacts)
                    verified = [c for c in contacts if is_contact_sendable(c)]
                    summary["contacts_verified"] += len(verified)

                    # Pick at most 1 verified contact to avoid multi-threading a company
                    for contact in verified[:1]:
                        existing_outreach = (
                            await sess.execute(
                                select(OutreachEmail).where(
                                    OutreachEmail.hr_contact_id == contact.id
                                )
                            )
                        ).scalars().first()
                        if existing_outreach is not None:
                            continue

                        email_row = await self.mailer.process_outreach_for_contact(
                            sess=sess,
                            job=job,
                            hr_contact=contact,
                            mode_override=sending_mode,
                        )
                        summary["emails_processed"] += 1
                        if email_row.status == "DRAFTED":
                            summary["drafted"] += 1
                        elif email_row.status == "SENT":
                            summary["sent"] += 1
                        elif email_row.status == "QUEUED":
                            summary["queued"] += 1
                        elif email_row.status == "QUARANTINED":
                            summary["quarantined"] += 1

                # 3. Process due follow-ups
                summary["followups"] = await self.mailer.process_due_followups(
                    sess, mode_override=sending_mode
                )
        finally:
            if bridge is not None:
                await bridge.close()

        return summary

    async def run_all(
        self,
        mode: str = "draft",
        source_filter: str | None = None,
    ) -> dict[str, Any]:
        discovery_res = await self.run_discovery(
            source_filter=source_filter,
            dry_run=(mode == "draft"),
        )
        apply_res = await self.run_apply(mode=mode)
        outreach_res = await self.run_outreach(mode=mode)
        report_path, _ = await generate_daily_report(self.config, self.db)
        return {
            "discovery": discovery_res,
            "apply": apply_res,
            "outreach": outreach_res,
            "report_path": str(report_path),
        }
