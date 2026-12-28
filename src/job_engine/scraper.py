"""Module B: Job Extraction, URL Canonicalization, Deduplication & Cooldown Filtering."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from bs4 import BeautifulSoup
from sqlalchemy.ext.asyncio import AsyncSession

from job_engine.browser_bridge import ChromeBridge
from job_engine.config import AppConfig
from job_engine.db import (
    Database,
    Job,
    JobStatus,
    start_of_local_day_utc,
)

TRACKING_QUERY_PARAMS = {
    "fbclid",
    "gclid",
    "gh_src",
    "ref",
    "refId",
    "referrer",
    "source",
    "src",
    "trk",
    "trackingId",
    "currentJobId",
    "eBP",
    "recommendedFlavor",
}

PRESERVE_JOB_QUERY_PARAMS = {
    "gh_jid",
    "jobId",
    "job_id",
    "jk",
    "id",
    "jid",
    "reqId",
    "ashby_jid",
}

_NOISE_TITLE_PARENS = re.compile(
    r"\s*[\(\[]\s*(?:remote|hybrid|onsite|on-site|wfh|urgent|immediate|contract|full[- ]?time|part[- ]?time|india|bengaluru|bangalore|hyderabad|pune|delhi|ncr|mumbai|chennai)\s*[\)\]]\s*",
    re.IGNORECASE,
)
_NOISE_TITLE_SUFFIX = re.compile(
    r"\s*[-|–—]\s*(?:remote|hybrid|onsite|urgent|immediate joiner|bengaluru|bangalore|india)\s*$",
    re.IGNORECASE,
)

_YOE_RANGE_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:-|–|to)\s*(\d+(?:\.\d+)?)\s*\+?\s*(?:years?|yrs?)\b",
    re.IGNORECASE,
)
_YOE_SINGLE_RE = re.compile(
    r"(?:minimum|min\.?|at least|around)?\s*(\d+(?:\.\d+)?)\s*\+\s*(?:years?|yrs?)\b"
    r"|(?:minimum|min\.?|at least)\s*(\d+(?:\.\d+)?)\s*(?:years?|yrs?)\b"
    r"|(\d+(?:\.\d+)?)\s*(?:years?|yrs?)\s+(?:of\s+)?experience\b",
    re.IGNORECASE,
)
_SALARY_RE = re.compile(
    r"(?:₹|INR|Rs\.?)\s*\d+(?:\.\d+)?(?:\s*[-–to]+\s*\d+(?:\.\d+)?)?\s*(?:LPA|Lakhs?|L|Cr)\b"
    r"|\$\s*\d+(?:,\d{3})*(?:\s*[-–to]+\s*\$?\d+(?:,\d{3})*)?\s*(?:k|K|M|/yr|per year)?",
    re.IGNORECASE,
)


@dataclass(slots=True)
class RawJobPosting:
    company_name: str
    company_domain: str
    role_title: str
    jd_text: str
    apply_url: str
    source_name: str
    portal_type: str
    location: str = ""
    remote_type: str = "unknown"
    yoe_min: float | None = None
    yoe_max: float | None = None
    salary_text: str = ""
    page_url: str = ""


def canonicalize_url(raw_url: str) -> str:
    """Normalize a job URL and strip marketing/tracking query parameters."""
    parsed = urlparse((raw_url or "").strip())
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    path = parsed.path.rstrip("/") or "/"

    kept_params: list[tuple[str, str]] = []
    for key, val in parse_qsl(parsed.query, keep_blank_values=False):
        lower_k = key.lower()
        if lower_k.startswith("utm_") or key in TRACKING_QUERY_PARAMS or lower_k in TRACKING_QUERY_PARAMS:
            continue
        if key in PRESERVE_JOB_QUERY_PARAMS or lower_k in PRESERVE_JOB_QUERY_PARAMS:
            kept_params.append((key, val))
        elif "job" in lower_k or "req" in lower_k:
            kept_params.append((key, val))

    kept_params.sort(key=lambda kv: kv[0].lower())
    query = urlencode(kept_params)
    return urlunparse((scheme, netloc, path, "", query, ""))


def compute_url_hash(canonical_url: str) -> str:
    return hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()


def normalize_company_domain(
    raw_domain: str,
    company_name: str = "",
    url: str = "",
) -> str:
    """Derive a clean normalized company domain or deterministic slug."""
    candidate = (raw_domain or "").strip().lower()
    if candidate:
        if "://" in candidate:
            candidate = urlparse(candidate).netloc.lower()
        candidate = candidate.split("/")[0].split(":")[0]
        candidate = candidate.removeprefix("www.")
        if candidate:
            return candidate

    if url:
        parsed = urlparse(url)
        host = parsed.netloc.lower().removeprefix("www.")
        parts = [p for p in parsed.path.split("/") if p]
        # ATS boards host company slugs in path: boards.greenhouse.io/<company>
        if any(
            ats in host
            for ats in ("greenhouse.io", "lever.co", "ashbyhq.com", "myworkdayjobs.com")
        ):
            if "myworkdayjobs.com" in host:
                sub = host.split(".")[0]
                if sub:
                    return f"{sub}.workday"
            if parts:
                return f"{parts[0].lower()}.ats"

    slug = re.sub(r"[^a-z0-9]+", "-", (company_name or "unknown").lower()).strip("-")
    return f"{slug or 'unknown'}.local"


def normalize_role_title(title: str) -> str:
    """Normalize role title while preserving meaningful seniority identifiers."""
    text = (title or "").strip()
    text = _NOISE_TITLE_PARENS.sub(" ", text)
    text = _NOISE_TITLE_SUFFIX.sub("", text)
    text = text.lower()
    text = re.sub(r"[/|•·,]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def compute_dedupe_key(company_domain: str, normalized_role_title: str) -> str:
    raw = f"{company_domain.strip().lower()}::{normalized_role_title.strip().lower()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def extract_yoe_range(text: str) -> tuple[float | None, float | None]:
    """Extract min/max years of experience from JD text."""
    if not text:
        return None, None
    m_range = _YOE_RANGE_RE.search(text)
    if m_range:
        low = float(m_range.group(1))
        high = float(m_range.group(2))
        if low <= high <= 30:
            return low, high
    m_single = _YOE_SINGLE_RE.search(text)
    if m_single:
        for group in m_single.groups():
            if group is not None:
                val = float(group)
                if val <= 30:
                    return val, None
    return None, None


def extract_salary_text(text: str) -> str:
    if not text:
        return ""
    m = _SALARY_RE.search(text)
    return m.group(0).strip() if m else ""


def infer_remote_type(location: str, jd_text: str) -> str:
    combined = f"{location} {jd_text[:1200]}".lower()
    if "remote" in combined or "work from home" in combined or "wfh" in combined:
        if "hybrid" in combined:
            return "hybrid"
        return "remote"
    if "hybrid" in combined:
        return "hybrid"
    if "onsite" in combined or "on-site" in combined or "in-office" in combined:
        return "onsite"
    return "unknown"


def _extract_from_json_ld(soup: BeautifulSoup) -> dict[str, Any] | None:
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string or script.get_text()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("@type") == "JobPosting":
                return item
            graph = item.get("@graph")
            if isinstance(graph, list):
                for node in graph:
                    if isinstance(node, dict) and node.get("@type") == "JobPosting":
                        return node
    return None


def extract_job_from_html(
    html: str,
    page_url: str,
    source_name: str,
    portal_type: str,
) -> RawJobPosting | None:
    """Extract structured job fields from HTML using JSON-LD and semantic DOM fallback."""
    soup = BeautifulSoup(html or "", "html.parser")
    ld = _extract_from_json_ld(soup)

    title = ""
    company = ""
    company_domain = ""
    location = ""
    jd_text = ""
    salary_text = ""

    if ld:
        title = str(ld.get("title") or "").strip()
        org = ld.get("hiringOrganization") or {}
        if isinstance(org, dict):
            company = str(org.get("name") or "").strip()
            same_as = str(org.get("sameAs") or org.get("url") or "").strip()
            if same_as:
                company_domain = normalize_company_domain(same_as, company, page_url)
        job_loc = ld.get("jobLocation") or {}
        if isinstance(job_loc, list) and job_loc:
            job_loc = job_loc[0]
        if isinstance(job_loc, dict):
            addr = job_loc.get("address") or {}
            if isinstance(addr, dict):
                parts = [
                    str(addr.get("addressLocality") or "").strip(),
                    str(addr.get("addressRegion") or "").strip(),
                    str(addr.get("addressCountry") or "").strip(),
                ]
                location = ", ".join(p for p in parts if p)
        desc_html = str(ld.get("description") or "")
        if desc_html:
            jd_text = BeautifulSoup(desc_html, "html.parser").get_text("\n", strip=True)

    if not title:
        h1 = soup.find("h1")
        if h1:
            title = h1.get_text(" ", strip=True)
        elif soup.title:
            title = soup.title.get_text(" ", strip=True).split("|")[0].split(" - ")[0].strip()

    if not company:
        meta_org = soup.find("meta", attrs={"property": "og:site_name"})
        if meta_org and meta_org.get("content"):
            company = str(meta_org["content"]).strip()
        elif soup.title and " at " in soup.title.get_text():
            company = soup.title.get_text().split(" at ")[-1].split("|")[0].strip()

    if not jd_text:
        main_el = (
            soup.find("main")
            or soup.find(attrs={"role": "main"})
            or soup.find(id=re.compile(r"content|job|description", re.I))
            or soup.body
        )
        if main_el:
            jd_text = main_el.get_text("\n", strip=True)

    if not title or len(jd_text) < 40:
        return None

    if not company:
        company = "Unknown Company"

    if not company_domain:
        company_domain = normalize_company_domain("", company, page_url)

    yoe_min, yoe_max = extract_yoe_range(jd_text)
    if not salary_text:
        salary_text = extract_salary_text(jd_text)

    remote_type = infer_remote_type(location, jd_text)

    return RawJobPosting(
        company_name=company,
        company_domain=company_domain,
        role_title=title,
        jd_text=jd_text,
        apply_url=canonicalize_url(page_url),
        source_name=source_name,
        portal_type=portal_type,
        location=location,
        remote_type=remote_type,
        yoe_min=yoe_min,
        yoe_max=yoe_max,
        salary_text=salary_text,
        page_url=page_url,
    )


class JobDiscoveryService:
    """Ingests, deduplicates, filters blacklist/cooldown, and discovers jobs."""

    def __init__(self, config: AppConfig, db: Database) -> None:
        self.config = config
        self.db = db

    async def ingest_posting(
        self,
        sess: AsyncSession,
        posting: RawJobPosting,
        now: datetime | None = None,
    ) -> tuple[Job, str]:
        """Deduplicate and enforce blacklist/cooldown BEFORE scoring.

        Returns `(job_record, outcome)` where `outcome` is one of:
        `INGESTED`, `SKIPPED_DUPLICATE`, `SKIPPED_BLACKLIST`, `SKIPPED_COOLDOWN`.
        """
        canonical = canonicalize_url(posting.apply_url or posting.page_url)
        url_hash = compute_url_hash(canonical)
        norm_domain = normalize_company_domain(
            posting.company_domain, posting.company_name, canonical
        )
        norm_title = normalize_role_title(posting.role_title)
        dedupe_key = compute_dedupe_key(norm_domain, norm_title)

        existing = await self.db.find_duplicate_job(sess, url_hash, dedupe_key)
        if existing is not None:
            return existing, JobStatus.SKIPPED_DUPLICATE.value

        is_blacklisted = self.config.is_company_blacklisted(posting.company_name, norm_domain)
        company = await self.db.get_or_create_company(
            sess,
            name=posting.company_name,
            domain=norm_domain,
            is_blacklisted=is_blacklisted,
        )

        status = JobStatus.DISCOVERED.value
        skip_reason = ""
        outcome = "INGESTED"

        if is_blacklisted or company.is_blacklisted:
            status = JobStatus.SKIPPED_BLACKLIST.value
            skip_reason = f"Company {posting.company_name} ({norm_domain}) is blacklisted."
            outcome = JobStatus.SKIPPED_BLACKLIST.value
        else:
            in_cooldown, until = await self.db.is_company_in_cooldown(
                sess,
                norm_domain,
                self.config.rules.companies.company_cooldown_days,
                now=now,
            )
            if in_cooldown:
                status = JobStatus.SKIPPED_COOLDOWN.value
                until_str = until.strftime("%Y-%m-%d") if until else "unknown"
                skip_reason = f"Company {norm_domain} is in cooldown until {until_str}."
                outcome = JobStatus.SKIPPED_COOLDOWN.value

        yoe_min, yoe_max = posting.yoe_min, posting.yoe_max
        if yoe_min is None and posting.jd_text:
            yoe_min, yoe_max = extract_yoe_range(posting.jd_text)

        salary_text = posting.salary_text or extract_salary_text(posting.jd_text)
        remote_type = (
            posting.remote_type
            if posting.remote_type != "unknown"
            else infer_remote_type(posting.location, posting.jd_text)
        )

        job = Job(
            company_id=company.id,
            company_name=posting.company_name.strip(),
            company_domain=norm_domain,
            role_title=posting.role_title.strip(),
            normalized_role_title=norm_title,
            dedupe_key=dedupe_key,
            canonical_url=canonical,
            url_hash=url_hash,
            source_name=posting.source_name,
            portal_type=posting.portal_type,
            location=posting.location.strip(),
            remote_type=remote_type,
            yoe_min=yoe_min,
            yoe_max=yoe_max,
            salary_text=salary_text,
            jd_text=posting.jd_text,
            apply_url=canonical,
            status=status,
            skip_reason=skip_reason,
        )
        sess.add(job)
        await sess.flush()
        return job, outcome

    async def discover_from_chrome(
        self,
        bridge: ChromeBridge,
        source_filter: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Scan matching open Chrome tabs (and optional configured board URLs)."""
        summary: dict[str, Any] = {
            "scanned_tabs": 0,
            "ingested_jobs": [],
            "duplicates": 0,
            "skipped_blacklist": 0,
            "skipped_cooldown": 0,
            "needs_human": 0,
            "cap_reached_sources": [],
        }
        day_start = start_of_local_day_utc(self.config.outreach.active_window.timezone)
        tabs = await bridge.get_matching_open_tabs() if self.config.sources.discovery.read_open_chrome_tabs else []

        if self.config.sources.discovery.navigate_configured_urls:
            for src in self.config.sources.sources:
                if not src.enabled:
                    continue
                if source_filter and src.name.lower() != source_filter.lower():
                    continue
                for url in src.board_urls[: self.config.sources.discovery.max_pages_per_source_per_run]:
                    page = await bridge.open_url(url)
                    tabs_title = await page.title()
                    from job_engine.browser_bridge import MatchedTab

                    tabs.append(MatchedTab(source=src, page=page, url=page.url, title=tabs_title))

        async with self.db.session() as sess:
            for tab in tabs:
                if limit is not None and summary["scanned_tabs"] >= limit:
                    break
                if source_filter and tab.source.name.lower() != source_filter.lower():
                    continue

                scrapes_today = await self.db.count_scrapes_since(
                    sess, tab.source.name, day_start
                )
                if scrapes_today >= tab.source.daily_scrape_cap:
                    if tab.source.name not in summary["cap_reached_sources"]:
                        summary["cap_reached_sources"].append(tab.source.name)
                    continue

                summary["scanned_tabs"] += 1
                blocker = await bridge.detect_human_blocker(tab.page)
                if blocker.blocked:
                    shot = await bridge.capture_screenshot(
                        tab.page, f"discovery_{tab.source.name}"
                    )
                    await self.db.add_human_item(
                        sess,
                        entity_type="job_discovery",
                        blocker_type=blocker.blocker_type or "NEEDS_HUMAN",
                        reason=blocker.reason,
                        source_name=tab.source.name,
                        url=tab.url,
                        screenshot_path=shot,
                    )
                    summary["needs_human"] += 1
                    continue

                html = await tab.page.content()
                posting = extract_job_from_html(
                    html=html,
                    page_url=tab.url,
                    source_name=tab.source.name,
                    portal_type=tab.source.portal_type,
                )
                if posting is None:
                    continue

                job, outcome = await self.ingest_posting(sess, posting)
                if outcome == "INGESTED":
                    summary["ingested_jobs"].append(job.id)
                elif outcome == JobStatus.SKIPPED_DUPLICATE.value:
                    summary["duplicates"] += 1
                elif outcome == JobStatus.SKIPPED_BLACKLIST.value:
                    summary["skipped_blacklist"] += 1
                elif outcome == JobStatus.SKIPPED_COOLDOWN.value:
                    summary["skipped_cooldown"] += 1

            await self.db.log_action(
                sess,
                stage="discovery",
                message=f"Scanned {summary['scanned_tabs']} tabs; ingested {len(summary['ingested_jobs'])} new jobs.",
                details=summary,
            )

        return summary
