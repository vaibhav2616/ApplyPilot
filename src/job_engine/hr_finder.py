"""Module E: HR Contact Discovery & Multi-Stage Email Verification."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import quote_plus

import aiosmtplib
import dns.resolver
import httpx
from bs4 import BeautifulSoup
from email_validator import EmailNotValidError, validate_email
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from job_engine.browser_bridge import ChromeBridge
from job_engine.config import AppConfig
from job_engine.db import Company, Database, HRContact, Job, VerificationStatus, utcnow

logger = logging.getLogger(__name__)

_EMAIL_RE = re.compile(r"\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}\b")
_HR_ROLE_KEYWORDS = (
    "recruiter",
    "talent acquisition",
    "technical recruiting",
    "people ops",
    "human resources",
    "hr ",
    "hiring manager",
    "engineering manager",
    "vp engineering",
    "head of engineering",
    "cto",
    "founder",
)


@dataclass(slots=True)
class DiscoveredContactCandidate:
    full_name: str
    title: str
    email: str
    company_domain: str
    source: str
    linkedin_url: str = ""


@dataclass(slots=True)
class VerificationOutcome:
    email: str
    normalized_email: str
    status: VerificationStatus
    is_sendable: bool
    syntax_ok: bool
    mx_ok: bool
    mx_hosts: list[str] = field(default_factory=list)
    smtp_or_api_status: str = "skipped"
    details: dict[str, Any] = field(default_factory=dict)


def is_contact_sendable(status_or_contact: VerificationStatus | str | HRContact) -> bool:
    """Quarantine gate: ONLY VERIFIED contacts may ever be auto-sent."""
    if isinstance(status_or_contact, HRContact):
        val = status_or_contact.verification_status
    elif isinstance(status_or_contact, VerificationStatus):
        val = status_or_contact.value
    else:
        val = str(status_or_contact)
    return val == VerificationStatus.VERIFIED.value


def check_email_syntax(
    email: str,
    ignore_role_prefixes: list[str],
) -> tuple[bool, str, str]:
    """Validate email syntax and reject role/noreply trap addresses."""
    raw = (email or "").strip()
    if not raw:
        return False, "", "Empty email address."
    try:
        info = validate_email(raw, check_deliverability=False)
        normalized = info.normalized.lower()
    except EmailNotValidError as exc:
        return False, "", f"Invalid email syntax: {exc}"

    local_part = normalized.split("@", 1)[0]
    for prefix in ignore_role_prefixes:
        p = prefix.strip().lower()
        if p and (local_part == p or local_part.startswith(f"{p}+") or local_part.startswith(f"{p}.")):
            return False, normalized, f"Role/trap local-part rejected ({p}@)."
    return True, normalized, "Syntax valid."


def _default_mx_lookup(domain: str) -> list[str]:
    answers = dns.resolver.resolve(domain, "MX", lifetime=5.0)
    records = sorted(
        [(int(r.preference), str(r.exchange).rstrip(".")) for r in answers],
        key=lambda item: item[0],
    )
    return [host for _, host in records if host]


async def check_dns_mx(
    domain: str,
    mx_resolver: Callable[[str], list[str]] | None = None,
) -> tuple[bool, list[str], str]:
    """Look up MX records for a domain."""
    resolver_fn = mx_resolver or _default_mx_lookup
    try:
        hosts = await asyncio.to_thread(resolver_fn, domain)
        if not hosts:
            return False, [], f"No MX records returned for {domain}."
        return True, hosts, f"MX records found: {', '.join(hosts[:3])}"
    except Exception as exc:
        return False, [], f"MX lookup failed for {domain}: {exc}"


async def probe_smtp_rcpt(
    email: str,
    mx_host: str,
    helo_domain: str,
    from_email: str,
) -> tuple[str, str]:
    """Perform passive SMTP RCPT TO verification without sending any email."""
    smtp = aiosmtplib.SMTP(hostname=mx_host, port=25, timeout=6.0)
    try:
        await smtp.connect()
        await smtp.ehlo(hostname=helo_domain)
        code_from, msg_from = await smtp.mail(from_email)
        if code_from >= 400:
            return "inconclusive", f"MAIL FROM rejected ({code_from}): {msg_from}"
        code_rcpt, msg_rcpt = await smtp.rcpt(email)
        if 200 <= code_rcpt < 300:
            return "deliverable", f"SMTP accepted RCPT TO ({code_rcpt})"
        if code_rcpt >= 500:
            return "undeliverable", f"SMTP rejected recipient ({code_rcpt}): {msg_rcpt}"
        return "inconclusive", f"SMTP temporary response ({code_rcpt}): {msg_rcpt}"
    except Exception as exc:
        return "inconclusive", f"SMTP probe unavailable: {exc}"
    finally:
        try:
            await smtp.quit()
        except Exception:
            pass


async def check_hunter_verifier(email: str, api_key: str) -> tuple[str, str]:
    """Optional Hunter.io email-verifier API check when HUNTER_API_KEY is configured."""
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(
                "https://api.hunter.io/v2/email-verifier",
                params={"email": email, "api_key": api_key},
            )
            resp.raise_for_status()
            payload = resp.json().get("data", {})
            status = str(payload.get("status") or "").lower()
            if status in ("valid", "deliverable"):
                return "deliverable", f"Hunter status={status} score={payload.get('score')}"
            if status in ("invalid", "disposable"):
                return "undeliverable", f"Hunter status={status}"
            return "inconclusive", f"Hunter status={status or 'unknown'}"
    except Exception as exc:
        return "inconclusive", f"Hunter verifier error: {exc}"


async def verify_email_address(
    email: str,
    config: AppConfig,
    mx_resolver: Callable[[str], list[str]] | None = None,
    smtp_probe: Callable[[str, str, str, str], Any] | None = None,
    api_verifier: Callable[[str, str], Any] | None = None,
) -> VerificationOutcome:
    """Verify an email through syntax -> DNS MX -> optional SMTP/API probe.

    Unverified or rejected emails are explicitly quarantined (`is_sendable=False`).
    """
    syntax_ok, normalized, syntax_msg = check_email_syntax(
        email, config.rules.hr_discovery.ignore_role_prefixes
    )
    if not syntax_ok:
        return VerificationOutcome(
            email=email,
            normalized_email=normalized or email.strip().lower(),
            status=VerificationStatus.QUARANTINED,
            is_sendable=False,
            syntax_ok=False,
            mx_ok=False,
            smtp_or_api_status="not_run",
            details={"reason": syntax_msg},
        )

    domain = normalized.split("@", 1)[1]
    mx_ok, mx_hosts, mx_msg = await check_dns_mx(domain, mx_resolver=mx_resolver)
    if not mx_ok:
        return VerificationOutcome(
            email=email,
            normalized_email=normalized,
            status=VerificationStatus.QUARANTINED,
            is_sendable=False,
            syntax_ok=True,
            mx_ok=False,
            mx_hosts=[],
            smtp_or_api_status="not_run",
            details={"syntax": syntax_msg, "mx": mx_msg, "reason": mx_msg},
        )

    probe_status = "skipped"
    probe_detail = "Optional SMTP/API probe not enabled."

    if config.env.hunter_api_key:
        fn = api_verifier or check_hunter_verifier
        probe_status, probe_detail = await fn(normalized, config.env.hunter_api_key)
    elif config.env.smtp_verify_enabled or smtp_probe is not None:
        fn_smtp = smtp_probe or probe_smtp_rcpt
        probe_status, probe_detail = await fn_smtp(
            normalized,
            mx_hosts[0],
            config.env.smtp_verify_helo_domain,
            config.env.smtp_verify_from_email,
        )

    if probe_status == "undeliverable":
        return VerificationOutcome(
            email=email,
            normalized_email=normalized,
            status=VerificationStatus.QUARANTINED,
            is_sendable=False,
            syntax_ok=True,
            mx_ok=True,
            mx_hosts=mx_hosts,
            smtp_or_api_status=probe_status,
            details={"syntax": syntax_msg, "mx": mx_msg, "probe": probe_detail},
        )

    require_probe = config.rules.hr_discovery.require_smtp_or_api_verification
    if require_probe and probe_status != "deliverable":
        return VerificationOutcome(
            email=email,
            normalized_email=normalized,
            status=VerificationStatus.MX_OK,
            is_sendable=False,
            syntax_ok=True,
            mx_ok=True,
            mx_hosts=mx_hosts,
            smtp_or_api_status=probe_status,
            details={
                "syntax": syntax_msg,
                "mx": mx_msg,
                "probe": probe_detail,
                "reason": "Strict SMTP/API deliverability confirmation required.",
            },
        )

    return VerificationOutcome(
        email=email,
        normalized_email=normalized,
        status=VerificationStatus.VERIFIED,
        is_sendable=True,
        syntax_ok=True,
        mx_ok=True,
        mx_hosts=mx_hosts,
        smtp_or_api_status=probe_status,
        details={"syntax": syntax_msg, "mx": mx_msg, "probe": probe_detail},
    )


def infer_email_patterns(full_name: str, company_domain: str) -> list[str]:
    """Generate candidate corporate email permutations for a named recruiter/HM."""
    parts = [re.sub(r"[^a-z]", "", p.lower()) for p in full_name.strip().split() if p.strip()]
    parts = [p for p in parts if p]
    if not parts or not company_domain or "." not in company_domain or company_domain.endswith(".local"):
        return []
    first = parts[0]
    last = parts[-1] if len(parts) > 1 else ""
    candidates = [f"{first}@{company_domain}"]
    if last:
        candidates.insert(0, f"{first}.{last}@{company_domain}")
        candidates.append(f"{first[0]}{last}@{company_domain}")
    return candidates


class HRContactFinder:
    """Discovers and verifies HR / Hiring Manager contacts with strict company thread caps."""

    def __init__(self, config: AppConfig, db: Database) -> None:
        self.config = config
        self.db = db

    async def _scrape_company_pages(
        self, company_name: str, company_domain: str
    ) -> list[DiscoveredContactCandidate]:
        if "." not in company_domain or company_domain.endswith((".local", ".ats", ".workday")):
            return []
        candidates: list[DiscoveredContactCandidate] = []
        seen_emails: set[str] = set()
        paths = ("/careers", "/team", "/about", "/contact")
        async with httpx.AsyncClient(timeout=6.0, follow_redirects=True) as client:
            for path in paths:
                url = f"https://{company_domain}{path}"
                try:
                    resp = await client.get(url)
                    if resp.status_code >= 400:
                        continue
                    text = BeautifulSoup(resp.text, "html.parser").get_text(" ", strip=True)
                    for match in _EMAIL_RE.findall(text):
                        email = match.lower()
                        if email in seen_emails or not email.endswith(f"@{company_domain}"):
                            continue
                        seen_emails.add(email)
                        local = email.split("@", 1)[0]
                        name_guess = " ".join(p.capitalize() for p in re.split(r"[._\-]", local) if p)
                        candidates.append(
                            DiscoveredContactCandidate(
                                full_name=name_guess or f"{company_name} Talent Team",
                                title="Talent / Hiring Contact",
                                email=email,
                                company_domain=company_domain,
                                source="career_page",
                            )
                        )
                except Exception:
                    continue
        return candidates

    async def _search_apollo_api(
        self, company_domain: str, company_name: str
    ) -> list[DiscoveredContactCandidate]:
        if not self.config.env.apollo_api_key:
            return []
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(
                    "https://api.apollo.io/v1/mixed_people/search",
                    headers={"X-Api-Key": self.config.env.apollo_api_key},
                    json={
                        "q_organization_domains": company_domain,
                        "person_titles": [
                            "Technical Recruiter",
                            "Talent Acquisition",
                            "Engineering Manager",
                            "Head of Engineering",
                        ],
                        "page": 1,
                        "per_page": 5,
                    },
                )
                resp.raise_for_status()
                people = resp.json().get("people") or []
                out: list[DiscoveredContactCandidate] = []
                for p in people:
                    email = (p.get("email") or "").strip().lower()
                    if not email:
                        continue
                    out.append(
                        DiscoveredContactCandidate(
                            full_name=p.get("name") or f"{company_name} Recruiter",
                            title=p.get("title") or "Recruiter",
                            email=email,
                            company_domain=company_domain,
                            source="apollo",
                            linkedin_url=p.get("linkedin_url") or "",
                        )
                    )
                return out
        except Exception as exc:
            logger.warning("Apollo lookup failed for %s: %s", company_domain, exc)
            return []

    async def _search_hunter_domain(
        self, company_domain: str, company_name: str
    ) -> list[DiscoveredContactCandidate]:
        if not self.config.env.hunter_api_key:
            return []
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(
                    "https://api.hunter.io/v2/domain-search",
                    params={
                        "domain": company_domain,
                        "api_key": self.config.env.hunter_api_key,
                        "department": "hr,management,it",
                        "limit": 5,
                    },
                )
                resp.raise_for_status()
                emails = resp.json().get("data", {}).get("emails") or []
                out: list[DiscoveredContactCandidate] = []
                for item in emails:
                    val = (item.get("value") or "").strip().lower()
                    if not val:
                        continue
                    first = item.get("first_name") or ""
                    last = item.get("last_name") or ""
                    full_name = f"{first} {last}".strip() or f"{company_name} Contact"
                    out.append(
                        DiscoveredContactCandidate(
                            full_name=full_name,
                            title=item.get("position") or "Talent / Engineering",
                            email=val,
                            company_domain=company_domain,
                            source="hunter",
                            linkedin_url=item.get("linkedin") or "",
                        )
                    )
                return out
        except Exception as exc:
            logger.warning("Hunter domain-search failed for %s: %s", company_domain, exc)
            return []

    async def _search_public_web(
        self, company_name: str, company_domain: str
    ) -> list[DiscoveredContactCandidate]:
        """Search public web results for named recruiters/engineering managers."""
        if not self.config.rules.hr_discovery.enable_web_search:
            return []
        query = f'"{company_name}" ("technical recruiter" OR "talent acquisition" OR "engineering manager")'
        url = f"https://html.duckduckgo.com/html/?q={quote_plus(query)}"
        candidates: list[DiscoveredContactCandidate] = []
        try:
            async with httpx.AsyncClient(
                timeout=8.0,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            ) as client:
                resp = await client.get(url)
                if resp.status_code != 200:
                    return []
                soup = BeautifulSoup(resp.text, "html.parser")
                for result in soup.select(".result__a, .result__title")[:6]:
                    title_text = result.get_text(" ", strip=True)
                    lower = title_text.lower()
                    if not any(k in lower for k in _HR_ROLE_KEYWORDS):
                        continue
                    # Extract plausible "First Last" prefix before "-" or "|"
                    name_part = re.split(r"\s[-|–]\s", title_text)[0].strip()
                    if 2 <= len(name_part.split()) <= 3:
                        inferred = (
                            infer_email_patterns(name_part, company_domain)
                            if self.config.rules.hr_discovery.enable_pattern_inference
                            else []
                        )
                        for email in inferred[:1]:
                            candidates.append(
                                DiscoveredContactCandidate(
                                    full_name=name_part,
                                    title="Recruiter / Hiring Manager",
                                    email=email,
                                    company_domain=company_domain,
                                    source="web_search",
                                )
                            )
        except Exception as exc:
            logger.debug("Public web HR search failed for %s: %s", company_name, exc)
        return candidates

    async def _search_linkedin_safe(
        self,
        sess: AsyncSession,
        bridge: ChromeBridge | None,
        company_name: str,
        company_domain: str,
    ) -> list[DiscoveredContactCandidate]:
        """Bounded LinkedIn people lookup respecting strict daily profile view caps."""
        rules = self.config.rules.hr_discovery
        if not rules.enable_linkedin_search or bridge is None:
            return []

        today_key = utcnow().strftime("%Y-%m-%d")
        stored_date = await self.db.get_state(sess, "linkedin_views_date", "")
        count = int(await self.db.get_state(sess, "linkedin_views_count", "0") or "0")
        if stored_date != today_key:
            count = 0
            await self.db.set_state(sess, "linkedin_views_date", today_key)
            await self.db.set_state(sess, "linkedin_views_count", "0")

        if count >= rules.linkedin_daily_profile_view_cap:
            logger.info("LinkedIn daily safe view cap (%d) reached.", rules.linkedin_daily_profile_view_cap)
            return []

        query = quote_plus(f"{company_name} technical recruiter OR engineering manager")
        search_url = f"https://www.linkedin.com/search/results/people/?keywords={query}"
        page = await bridge.open_url(search_url)
        blocker = await bridge.detect_human_blocker(page)
        if blocker.blocked:
            shot = await bridge.capture_screenshot(page, f"linkedin_hr_{company_domain}")
            await self.db.add_human_item(
                sess,
                entity_type="hr_discovery",
                source_name="linkedin",
                url=page.url,
                blocker_type=blocker.blocker_type or "NEEDS_HUMAN",
                reason=blocker.reason,
                screenshot_path=shot,
            )
            return []

        await self.db.set_state(sess, "linkedin_views_count", str(count + 1))
        html = await page.content()
        soup = BeautifulSoup(html, "html.parser")
        candidates: list[DiscoveredContactCandidate] = []
        for card in soup.select("span[aria-hidden='true']")[:8]:
            name_txt = card.get_text(" ", strip=True)
            if 2 <= len(name_txt.split()) <= 3 and name_txt.replace(" ", "").isalpha():
                for email in infer_email_patterns(name_txt, company_domain)[:1]:
                    candidates.append(
                        DiscoveredContactCandidate(
                            full_name=name_txt,
                            title="Talent / Engineering",
                            email=email,
                            company_domain=company_domain,
                            source="linkedin",
                        )
                    )
                if len(candidates) >= 2:
                    break
        return candidates

    async def discover_and_verify_for_job(
        self,
        sess: AsyncSession,
        job: Job,
        bridge: ChromeBridge | None = None,
        extra_candidates: list[DiscoveredContactCandidate] | None = None,
    ) -> list[HRContact]:
        """Discover, verify, and persist HR contacts for a high-fit job."""
        if not self.config.rules.hr_discovery.enabled:
            return []
        if (job.fit_score or 0.0) < self.config.rules.hr_discovery.min_fit_score_for_hr:
            return []
        if job.company_id is None:
            return []

        active_threads = await self.db.count_active_hr_threads_for_company(sess, job.company_id)
        if active_threads >= self.config.rules.companies.max_hr_contacts_per_company:
            logger.info(
                "Company %s already has %d active HR thread(s); skipping HR discovery.",
                job.company_domain,
                active_threads,
            )
            return []

        raw_candidates: list[DiscoveredContactCandidate] = list(extra_candidates or [])
        if self.config.rules.hr_discovery.enable_career_page_scrape:
            raw_candidates.extend(
                await self._scrape_company_pages(job.company_name, job.company_domain)
            )
        raw_candidates.extend(await self._search_apollo_api(job.company_domain, job.company_name))
        raw_candidates.extend(await self._search_hunter_domain(job.company_domain, job.company_name))
        raw_candidates.extend(await self._search_public_web(job.company_name, job.company_domain))
        raw_candidates.extend(
            await self._search_linkedin_safe(sess, bridge, job.company_name, job.company_domain)
        )

        persisted: list[HRContact] = []
        seen_emails: set[str] = set()
        cap = self.config.rules.hr_discovery.max_contacts_discovered_per_company

        for cand in raw_candidates:
            if len(persisted) >= cap:
                break
            norm_key = cand.email.strip().lower()
            if not norm_key or norm_key in seen_emails:
                continue
            seen_emails.add(norm_key)

            existing = (
                await sess.execute(select(HRContact).where(HRContact.email == norm_key))
            ).scalar_one_or_none()
            if existing is not None:
                persisted.append(existing)
                continue

            outcome = await verify_email_address(cand.email, self.config)
            contact = HRContact(
                company_id=job.company_id,
                job_id=job.id,
                full_name=cand.full_name,
                title=cand.title,
                email=outcome.normalized_email,
                company_domain=cand.company_domain,
                source=cand.source,
                linkedin_url=cand.linkedin_url,
                verification_status=outcome.status.value,
                verification_details_json=json.dumps(outcome.details),
                verified_at=utcnow() if outcome.is_sendable else None,
            )
            sess.add(contact)
            await sess.flush()
            persisted.append(contact)

        return persisted
