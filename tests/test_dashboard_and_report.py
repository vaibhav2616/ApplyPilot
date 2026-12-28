"""Unit tests for Daily Report generation, Doctor diagnostics, and FastAPI Dashboard."""

from __future__ import annotations

from fastapi.testclient import TestClient

from job_engine.config import AppConfig
from job_engine.dashboard.app import create_dashboard_app
from job_engine.db import Database, HRContact, HumanInterventionItem, Job, JobStatus, VerificationStatus
from job_engine.reporter import generate_daily_report, run_doctor


async def test_doctor_and_daily_report(app_config: AppConfig, db: Database) -> None:
    doc = await run_doctor(app_config, db)
    components = {c["component"]: c for c in doc["checks"]}
    assert components["resumes.pdfs"]["ok"] is True
    assert components["sqlite.db"]["ok"] is True
    assert doc["healthy"] is True

    async with db.session() as sess:
        c = await db.get_or_create_company(sess, "ReportCo", "reportco.io")
        sess.add(
            Job(
                company_id=c.id,
                company_name="ReportCo",
                company_domain="reportco.io",
                role_title="Backend Engineer",
                normalized_role_title="backend engineer",
                dedupe_key="dk_rep",
                canonical_url="https://reportco.io/jobs/1",
                url_hash="uh_rep",
                source_name="greenhouse",
                portal_type="greenhouse",
                status=JobStatus.SKIPPED_LOW_FIT.value,
                skip_reason="Score 55.0 < 75.0",
            )
        )
        sess.add(
            HRContact(
                company_id=c.id,
                full_name="Asha Roy",
                email="asha@reportco.io",
                company_domain="reportco.io",
                source="career_page",
                verification_status=VerificationStatus.VERIFIED.value,
            )
        )
        sess.add(
            HumanInterventionItem(
                entity_type="application",
                source_name="naukri",
                url="https://naukri.com/login",
                blocker_type="OTP_REQUIRED",
                reason="Detected OTP prompt",
            )
        )

    report_path, markdown = await generate_daily_report(app_config, db)
    assert report_path.exists()
    assert "ReportCo" in markdown
    assert "OTP_REQUIRED" in markdown
    assert "Skipped JDs" in markdown


def test_dashboard_routes(app_config: AppConfig) -> None:
    app = create_dashboard_app(config=app_config)
    with TestClient(app) as client:
        html_resp = client.get("/")
        assert html_resp.status_code == 200
        assert "Job Application" in html_resp.text

        overview_resp = client.get("/api/overview")
        assert overview_resp.status_code == 200
        payload = overview_resp.json()
        assert "kpis" in payload
        assert "jobs" in payload

        rep_resp = client.post("/api/report/generate")
        assert rep_resp.status_code == 200
        assert "Daily Job & Outreach Digest" in rep_resp.json()["markdown"]
