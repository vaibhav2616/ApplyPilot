"""Unit tests for URL canonicalization, deduplication, blacklist, and cooldown gates."""

from __future__ import annotations

from datetime import timedelta

from job_engine.config import AppConfig
from job_engine.db import Database, JobStatus, utcnow
from job_engine.scraper import (
    JobDiscoveryService,
    RawJobPosting,
    canonicalize_url,
    compute_dedupe_key,
    extract_job_from_html,
    extract_yoe_range,
    normalize_company_domain,
    normalize_role_title,
)


def test_canonicalize_url_strips_tracking_preserves_job_id() -> None:
    u1 = "https://www.boards.greenhouse.io/acme/jobs/12345/?utm_source=linkedin&gh_src=abc&gh_jid=999"
    u2 = "https://boards.greenhouse.io/acme/jobs/12345?gh_jid=999&fbclid=xyz"
    assert canonicalize_url(u1) == canonicalize_url(u2)
    assert "gh_jid=999" in canonicalize_url(u1)
    assert "utm_source" not in canonicalize_url(u1)
    assert "fbclid" not in canonicalize_url(u1)


def test_role_and_domain_normalization() -> None:
    d1 = normalize_company_domain("https://www.AcmeCorp.com/careers")
    assert d1 == "acmecorp.com"
    t1 = normalize_role_title("Backend Engineer (Remote) - Bengaluru")
    t2 = normalize_role_title("Backend Engineer [Hybrid]")
    assert t1 == t2 == "backend engineer"
    assert compute_dedupe_key(d1, t1) == compute_dedupe_key(d1, t2)
    # Preserves meaningful seniority differences
    assert normalize_role_title("Senior Backend Engineer") != normalize_role_title("Backend Engineer")


def test_extract_yoe_and_json_ld_html() -> None:
    html = """
    <html><head>
      <script type="application/ld+json">
      {
        "@type": "JobPosting",
        "title": "Backend Software Engineer",
        "hiringOrganization": {"name": "NovaPay", "sameAs": "https://novapay.io"},
        "jobLocation": {"address": {"addressLocality": "Bengaluru", "addressCountry": "India"}},
        "description": "<p>Looking for 1-3 years experience with Python, FastAPI, PostgreSQL. Compensation: INR 18-24 LPA.</p>"
      }
      </script>
    </head><body></body></html>
    """
    posting = extract_job_from_html(
        html=html,
        page_url="https://boards.greenhouse.io/novapay/jobs/55?utm_medium=social",
        source_name="greenhouse",
        portal_type="greenhouse",
    )
    assert posting is not None
    assert posting.company_name == "NovaPay"
    assert posting.company_domain == "novapay.io"
    assert posting.yoe_min == 1.0
    assert posting.yoe_max == 3.0
    assert "18-24 LPA" in posting.salary_text
    assert extract_yoe_range("Minimum 2.5+ yrs in backend systems") == (2.5, None)


async def test_deduplication_by_url_and_normalized_company_role(
    app_config: AppConfig, db: Database
) -> None:
    service = JobDiscoveryService(app_config, db)
    p1 = RawJobPosting(
        company_name="StripeFlow",
        company_domain="stripeflow.io",
        role_title="Backend Engineer (Remote)",
        jd_text="Python FastAPI PostgreSQL microservices engineering role in Bengaluru.",
        apply_url="https://jobs.lever.co/stripeflow/abc?utm_source=linkedin",
        source_name="lever",
        portal_type="lever",
        location="Bengaluru",
    )
    p_same_url = RawJobPosting(
        company_name="StripeFlow",
        company_domain="stripeflow.io",
        role_title="Backend Engineer (Remote)",
        jd_text="Python FastAPI PostgreSQL microservices engineering role in Bengaluru.",
        apply_url="https://jobs.lever.co/stripeflow/abc?fbclid=track99",
        source_name="lever",
        portal_type="lever",
        location="Bengaluru",
    )
    p_cross_board_same_role = RawJobPosting(
        company_name="StripeFlow Inc",
        company_domain="www.stripeflow.io",
        role_title="Backend Engineer [Bengaluru]",
        jd_text="Same role posted on LinkedIn.",
        apply_url="https://www.linkedin.com/jobs/view/99887766/",
        source_name="linkedin",
        portal_type="linkedin",
        location="Bengaluru",
    )

    async with db.session() as sess:
        j1, o1 = await service.ingest_posting(sess, p1)
        j2, o2 = await service.ingest_posting(sess, p_same_url)
        j3, o3 = await service.ingest_posting(sess, p_cross_board_same_role)

    assert o1 == "INGESTED"
    assert o2 == JobStatus.SKIPPED_DUPLICATE.value
    assert o3 == JobStatus.SKIPPED_DUPLICATE.value
    assert j1.id == j2.id == j3.id


async def test_blacklist_and_cooldown_skip_before_scoring(
    app_config: AppConfig, db: Database
) -> None:
    service = JobDiscoveryService(app_config, db)
    blacklisted = RawJobPosting(
        company_name="Example Blocked Corp",
        company_domain="example-blocked-corp.com",
        role_title="Backend Engineer",
        jd_text="Python FastAPI PostgreSQL",
        apply_url="https://example-blocked-corp.com/jobs/1",
        source_name="greenhouse",
        portal_type="greenhouse",
    )

    now = utcnow()
    async with db.session() as sess:
        j_blk, o_blk = await service.ingest_posting(sess, blacklisted, now=now)
        assert o_blk == JobStatus.SKIPPED_BLACKLIST.value
        assert j_blk.status == JobStatus.SKIPPED_BLACKLIST.value

        # Create company touched 30 days ago (within 90-day cooldown)
        c_cool = await db.get_or_create_company(sess, "CoolTech", "cooltech.dev")
        c_cool.last_applied_at = now - timedelta(days=30)
        await sess.flush()

        cool_post = RawJobPosting(
            company_name="CoolTech",
            company_domain="cooltech.dev",
            role_title="AI Engineer",
            jd_text="LLM RAG Python",
            apply_url="https://cooltech.dev/jobs/2",
            source_name="ashby",
            portal_type="ashby",
        )
        j_cool, o_cool = await service.ingest_posting(sess, cool_post, now=now)
        assert o_cool == JobStatus.SKIPPED_COOLDOWN.value
        assert j_cool.status == JobStatus.SKIPPED_COOLDOWN.value

        # Simulate 95 days later (outside 90-day cooldown) on a different role
        future_post = RawJobPosting(
            company_name="CoolTech",
            company_domain="cooltech.dev",
            role_title="Staff Backend Engineer",
            jd_text="Python Distributed Systems",
            apply_url="https://cooltech.dev/jobs/3",
            source_name="ashby",
            portal_type="ashby",
        )
        j_ok, o_ok = await service.ingest_posting(
            sess, future_post, now=now + timedelta(days=95)
        )
        assert o_ok == "INGESTED"
        assert j_ok.status == JobStatus.DISCOVERED.value
