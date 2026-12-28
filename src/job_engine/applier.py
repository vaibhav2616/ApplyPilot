"""Module D: Accessibility-Driven Compliant Auto-Applier & Review Queue."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from job_engine.browser_bridge import ChromeBridge
from job_engine.config import AppConfig, ProfileConfig, ResumeProfileConfig
from job_engine.db import (
    Application,
    ApplicationStatus,
    Company,
    Database,
    Job,
    JobStatus,
    start_of_local_day_utc,
    utcnow,
)
from job_engine.matcher import ParsedResume, ResumeCache

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class FormFieldDescriptor:
    role: str
    label: str
    name: str = ""
    placeholder: str = ""
    tag: str = "input"
    input_type: str = "text"
    required: bool = False
    options: list[str] = field(default_factory=list)
    selector_hint: str = ""

    @property
    def prompt_text(self) -> str:
        return " ".join(
            part.strip() for part in (self.label, self.placeholder, self.name) if part and part.strip()
        ).strip()


def _format_qa_template(
    template: str,
    profile: ProfileConfig,
    resume_cfg: ResumeProfileConfig,
    parsed_resume: ParsedResume | None,
    job: Job,
) -> str:
    skills = sorted(
        parsed_resume.matched_catalog_skills if parsed_resume else set(resume_cfg.primary_keywords)
    )
    matched_skills = ", ".join(skills[:5]) or ", ".join(resume_cfg.primary_keywords[:5])
    try:
        return template.format(
            company=job.company_name,
            role_title=job.role_title,
            role_focus=resume_cfg.experience_focus,
            matched_skills=matched_skills,
            full_name=profile.personal.full_name,
            yoe=profile.experience.total_yoe,
        )
    except KeyError:
        return template


def synthesize_grounded_answer(
    question_text: str,
    profile: ProfileConfig,
    resume_cfg: ResumeProfileConfig,
    parsed_resume: ParsedResume | None,
    job: Job,
) -> str:
    """Generate a concise screening answer grounded strictly in profile.yaml + selected resume.

    Never fabricates tools, years of experience, or projects.
    """
    q_lower = question_text.lower()
    skills_source = (
        sorted(parsed_resume.matched_catalog_skills)
        if parsed_resume and parsed_resume.matched_catalog_skills
        else list(resume_cfg.primary_keywords)
    )
    jd_lower = (job.jd_text or "").lower()
    overlapping = [s for s in skills_source if s in jd_lower][:4]
    if not overlapping:
        overlapping = skills_source[:4]
    skills_phrase = ", ".join(overlapping)

    if any(k in q_lower for k in ("experience", "project", "built", "background", "relevant")):
        return (
            f"With {profile.experience.total_yoe:g} years of experience ({profile.experience.current_title}), "
            f"{resume_cfg.pitch_angle} Key verified skills from my resume relevant to {job.role_title}: "
            f"{skills_phrase}."
        )
    if any(k in q_lower for k in ("why", "interest", "motivation", "fit")):
        return (
            f"I am applying for the {job.role_title} role at {job.company_name} because it aligns with "
            f"my focus on {resume_cfg.experience_focus.lower()} Using {skills_phrase}, I can contribute immediately."
        )
    if any(k in q_lower for k in ("challenge", "proud", "accomplishment", "summary", "about yourself")):
        return (
            f"I am a {profile.experience.current_title} ({profile.education.degree}, {profile.education.institution}) "
            f"focused on {resume_cfg.archetype} engineering. {resume_cfg.pitch_angle}"
        )
    return (
        f"Based on my {resume_cfg.archetype} background ({profile.experience.total_yoe:g} yrs experience, "
        f"{profile.education.degree}), I bring verified hands-on work in {skills_phrase}."
    )


async def _optional_llm_grounded_answer(
    config: AppConfig,
    question_text: str,
    resume_cfg: ResumeProfileConfig,
    parsed_resume: ParsedResume | None,
    job: Job,
) -> str | None:
    """Optional OpenAI-compatible grounded phrasing when LLM_API_KEY is configured."""
    if not config.env.llm_api_key:
        return None
    resume_excerpt = (parsed_resume.raw_text[:1500] if parsed_resume else resume_cfg.experience_focus)
    system_prompt = (
        "You answer job application screening questions concisely (<= 65 words). "
        "STRICT RULE: Use ONLY facts explicitly present in the provided Candidate Profile and Resume Excerpt. "
        "Do NOT invent any technology, employer, metric, or years of experience."
    )
    user_prompt = (
        f"Company: {job.company_name}\nRole: {job.role_title}\n"
        f"Candidate YOE: {config.profile.experience.total_yoe}, "
        f"Education: {config.profile.education.degree} ({config.profile.education.institution}), "
        f"Notice: {config.profile.experience.notice_period_text}\n"
        f"Resume Pitch: {resume_cfg.pitch_angle}\n"
        f"Resume Excerpt:\n{resume_excerpt}\n\n"
        f"Question: {question_text}"
    )
    url = config.env.llm_base_url.rstrip("/") + "/chat/completions"
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                url,
                headers={"Authorization": f"Bearer {config.env.llm_api_key}"},
                json={
                    "model": config.env.llm_model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    "temperature": 0.2,
                    "max_tokens": 140,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            text = data["choices"][0]["message"]["content"].strip()
            return text or None
    except Exception as exc:
        logger.warning("LLM grounded answer fallback triggered: %s", exc)
        return None


def resolve_standard_field_value(
    field: FormFieldDescriptor,
    profile: ProfileConfig,
    resume_cfg: ResumeProfileConfig,
    parsed_resume: ParsedResume | None,
    job: Job,
) -> tuple[str | None, str]:
    """Map semantic form field metadata strictly from profile.yaml and qa_bank."""
    text = field.prompt_text.lower()
    if not text:
        return None, "unmapped"

    p = profile.personal
    links = profile.links
    edu = profile.education
    exp = profile.experience
    prefs = profile.preferences
    auth = profile.work_authorization

    # Specific multi-word matches before generic ones
    mappings: list[tuple[tuple[str, ...], str]] = [
        (("first name", "first_name", "fname", "given name"), p.first_name),
        (("last name", "last_name", "lname", "family name", "surname"), p.last_name),
        (("full name", "your name", "candidate name", "applicant name"), p.full_name),
        (("email", "e-mail"), p.email),
        (("phone", "mobile", "contact number", "telephone"), p.phone),
        (("linkedin",), links.linkedin),
        (("github",), links.github),
        (("portfolio", "personal website", "website", "blog"), links.portfolio),
        (("leetcode",), links.leetcode),
        (("current location", "city", "location", "address"), p.current_location),
        (("university", "college", "school", "institution"), edu.institution),
        (("degree", "qualification", "education"), edu.degree),
        (("graduation year", "passing year", "grad year"), str(edu.graduation_year)),
        (("cgpa", "gpa", "percentage"), edu.cgpa or str(edu.cgpa_numeric)),
        (("notice period", "notice_period", "serving notice"), exp.notice_period_text or f"{exp.notice_period_days} days"),
        (("current ctc", "current salary", "present ctc"), exp.current_ctc_formatted or f"{exp.current_ctc_lpa:g} {exp.currency}"),
        (("expected ctc", "expected salary", "desired salary", "salary expectation"), exp.expected_ctc_formatted or f"{exp.expected_ctc_lpa:g} {exp.currency}"),
        (("years of experience", "total experience", "yoe", "work experience"), f"{exp.total_yoe:g}"),
        (("current company", "current employer", "present company"), exp.current_company),
        (("current title", "current role", "designation"), exp.current_title),
        (("sponsorship", "visa"), "No" if not auth.requires_visa_sponsorship else "Yes"),
        (("authorized to work", "work authorization", "legally authorized"), "Yes" if auth.authorized_countries else auth.authorized_to_work_text),
        (("relocate", "relocation"), "Yes" if prefs.open_to_relocation else "No"),
    ]

    for triggers, value in mappings:
        if any(t in text for t in triggers):
            if value:
                return value, "profile"

    # Single generic "name" fallback only when not company/project/file
    if re.search(r"\bname\b", text) and not any(
        bad in text for bad in ("company", "employer", "project", "file", "resume", "user")
    ):
        return p.full_name, "profile"

    for qa in profile.qa_bank:
        if any(pat.lower() in text for pat in qa.patterns):
            return _format_qa_template(qa.answer, profile, resume_cfg, parsed_resume, job), "qa_bank"

    return None, "unmapped"


async def inspect_accessible_form(page: Any) -> list[FormFieldDescriptor]:
    """Inspect form controls using Playwright accessibility tree + semantic DOM attributes."""
    ax_names: set[str] = set()
    try:
        snapshot = await page.accessibility.snapshot()
        if snapshot:
            stack = [snapshot]
            while stack:
                node = stack.pop()
                role = (node.get("role") or "").lower()
                name = (node.get("name") or "").strip()
                if role in {"textbox", "combobox", "listbox", "spinbutton", "checkbox", "radio"} and name:
                    ax_names.add(name)
                for child in node.get("children") or []:
                    stack.append(child)
    except Exception:
        pass

    raw_controls: list[dict[str, Any]] = await page.evaluate(
        """() => {
            const out = [];
            const elements = document.querySelectorAll('input, textarea, select');
            elements.forEach((el, idx) => {
                const style = window.getComputedStyle(el);
                const type = (el.getAttribute('type') || el.tagName.toLowerCase()).toLowerCase();
                if (type === 'hidden' || style.display === 'none' || style.visibility === 'hidden') {
                    return;
                }
                let label = '';
                if (el.id) {
                    const lab = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                    if (lab) label = lab.innerText.trim();
                }
                if (!label) {
                    const parentLab = el.closest('label');
                    if (parentLab) label = parentLab.innerText.trim();
                }
                if (!label && el.getAttribute('aria-labelledby')) {
                    const ids = el.getAttribute('aria-labelledby').split(/\\s+/);
                    label = ids.map(i => document.getElementById(i)?.innerText || '').join(' ').trim();
                }
                if (!label) {
                    label = el.getAttribute('aria-label') || '';
                }
                if (!label) {
                    const fs = el.closest('fieldset');
                    const leg = fs ? fs.querySelector('legend') : null;
                    if (leg) label = leg.innerText.trim();
                }
                const options = el.tagName.toLowerCase() === 'select'
                    ? Array.from(el.options).map(o => o.text.trim()).filter(Boolean)
                    : [];
                const attrSel = el.id
                    ? `#${CSS.escape(el.id)}`
                    : (el.name ? `${el.tagName.toLowerCase()}[name="${el.name}"]` : '');
                out.push({
                    tag: el.tagName.toLowerCase(),
                    input_type: type,
                    label: label.replace(/\\s+/g, ' ').trim(),
                    name: el.getAttribute('name') || '',
                    placeholder: el.getAttribute('placeholder') || '',
                    required: el.required || el.getAttribute('aria-required') === 'true',
                    options,
                    selector_hint: attrSel,
                });
            });
            return out;
        }"""
    )

    descriptors: list[FormFieldDescriptor] = []
    for item in raw_controls:
        label = item["label"]
        if not label and item["placeholder"] in ax_names:
            label = item["placeholder"]
        role = "combobox" if item["tag"] == "select" else "textbox"
        descriptors.append(
            FormFieldDescriptor(
                role=role,
                label=label,
                name=item["name"],
                placeholder=item["placeholder"],
                tag=item["tag"],
                input_type=item["input_type"],
                required=bool(item["required"]),
                options=list(item["options"]),
                selector_hint=item["selector_hint"],
            )
        )
    return descriptors


class CompliantAutoApplier:
    """Executes accessibility-first form filling, human-like pacing, and submission gates."""

    def __init__(self, config: AppConfig, db: Database) -> None:
        self.config = config
        self.db = db
        self.resume_cache = ResumeCache(config)

    async def _human_pause(self) -> None:
        app_rules = self.config.rules.application
        delay_ms = random.randint(app_rules.human_delay_min_ms, app_rules.human_delay_max_ms)
        await asyncio.sleep(delay_ms / 1000.0)

    def _get_resume_cfg(self, resume_id: str) -> ResumeProfileConfig:
        for r in self.config.resumes.resumes:
            if r.id == resume_id:
                return r
        return self.config.resumes.resumes[0]

    async def _fill_control(self, page: Any, field: FormFieldDescriptor, value: str) -> bool:
        locator = None
        if field.label:
            cand = page.get_by_label(field.label, exact=False)
            if await cand.count() > 0:
                locator = cand.first
        if locator is None and field.placeholder:
            cand = page.get_by_placeholder(field.placeholder, exact=False)
            if await cand.count() > 0:
                locator = cand.first
        if locator is None and field.selector_hint:
            cand = page.locator(field.selector_hint)
            if await cand.count() > 0:
                locator = cand.first
        if locator is None:
            return False

        if field.tag == "select":
            matched_opt = None
            val_lower = value.lower()
            for opt in field.options:
                if val_lower == opt.lower() or val_lower in opt.lower() or opt.lower() in val_lower:
                    matched_opt = opt
                    break
            if matched_opt:
                await locator.select_option(label=matched_opt)
                return True
            return False

        if field.input_type in ("checkbox", "radio"):
            if value.lower() in ("yes", "true", "1"):
                await locator.check()
                return True
            return False

        await locator.fill(value)
        return True

    async def _upload_resume_pdf(self, page: Any, pdf_path: Path) -> bool:
        if not pdf_path.exists():
            return False
        file_inputs = page.locator("input[type='file']")
        count = await file_inputs.count()
        if count <= 0:
            return False
        await file_inputs.first.set_input_files(str(pdf_path))
        return True

    async def apply_to_job(
        self,
        sess: AsyncSession,
        bridge: ChromeBridge,
        job: Job,
        review_before_submit_override: bool | None = None,
    ) -> Application | None:
        source_cfg = self.config.sources.get_source(job.source_name)
        day_start = start_of_local_day_utc(self.config.outreach.active_window.timezone)
        if source_cfg is not None:
            applied_today = await self.db.count_applications_since(
                sess, source_cfg.name, day_start
            )
            if applied_today >= source_cfg.daily_apply_cap:
                logger.info(
                    "Daily apply cap (%d) reached for source %s; skipping job %d",
                    source_cfg.daily_apply_cap,
                    source_cfg.name,
                    job.id,
                )
                return None

        resume_id = job.matched_resume_id or self.config.resumes.resumes[0].id
        resume_cfg = self._get_resume_cfg(resume_id)
        resume_pdf = self.config.resolve_path(resume_cfg.pdf_path)
        parsed_map = self.resume_cache.get_parsed_resumes(allow_missing_pdf=True)
        parsed_resume = parsed_map.get(resume_cfg.id)

        page = await bridge.open_url(job.apply_url or job.canonical_url)
        await self._human_pause()

        blocker = await bridge.detect_human_blocker(page)
        if blocker.blocked:
            shot = await bridge.capture_screenshot(page, f"blocked_job_{job.id}")
            job.status = JobStatus.NEEDS_HUMAN.value
            app = Application(
                job_id=job.id,
                resume_id=resume_cfg.id,
                resume_path=str(resume_pdf),
                source_name=job.source_name,
                status=ApplicationStatus.NEEDS_HUMAN.value,
                screenshot_path=shot,
                human_reason=blocker.reason,
            )
            sess.add(app)
            await sess.flush()
            await self.db.add_human_item(
                sess,
                entity_type="application",
                entity_id=app.id,
                source_name=job.source_name,
                url=page.url,
                blocker_type=blocker.blocker_type or "NEEDS_HUMAN",
                reason=blocker.reason,
                screenshot_path=shot,
            )
            return app

        fields = await inspect_accessible_form(page)
        answers: dict[str, str] = {}

        for field in fields:
            if field.input_type == "file":
                continue
            val, origin = resolve_standard_field_value(
                field=field,
                profile=self.config.profile,
                resume_cfg=resume_cfg,
                parsed_resume=parsed_resume,
                job=job,
            )
            if val is None and (field.tag == "textarea" or field.required):
                llm_ans = await _optional_llm_grounded_answer(
                    self.config, field.prompt_text, resume_cfg, parsed_resume, job
                )
                val = llm_ans or synthesize_grounded_answer(
                    field.prompt_text, self.config.profile, resume_cfg, parsed_resume, job
                )
                origin = "grounded_resume"

            if val is not None:
                filled = await self._fill_control(page, field, val)
                if filled:
                    answers[field.prompt_text or field.name or "field"] = f"[{origin}] {val}"
                    await self._human_pause()

        uploaded = await self._upload_resume_pdf(page, resume_pdf)
        if uploaded:
            answers["resume_upload"] = str(resume_pdf)
            await self._human_pause()

        review_mode = (
            review_before_submit_override
            if review_before_submit_override is not None
            else self.config.rules.application.review_before_submit
        )

        if review_mode:
            shot = (
                await bridge.capture_screenshot(page, f"review_job_{job.id}")
                if self.config.rules.application.save_screenshots
                else ""
            )
            job.status = JobStatus.QUEUED_REVIEW.value
            app = Application(
                job_id=job.id,
                resume_id=resume_cfg.id,
                resume_path=str(resume_pdf),
                source_name=job.source_name,
                status=ApplicationStatus.QUEUED_REVIEW.value,
                answers_json=json.dumps(answers, indent=2),
                screenshot_path=shot,
                human_reason="Queued for 1-click user review before final submission.",
            )
            sess.add(app)
            await sess.flush()
            await self.db.add_human_item(
                sess,
                entity_type="application",
                entity_id=app.id,
                source_name=job.source_name,
                url=page.url,
                blocker_type="REVIEW_REQUIRED",
                reason=f"Ready to submit {job.role_title} @ {job.company_name} with '{resume_cfg.id}' resume.",
                screenshot_path=shot,
            )
            return app

        return await self._submit_opened_page(sess, bridge, page, job, resume_cfg, resume_pdf, answers)

    async def _submit_opened_page(
        self,
        sess: AsyncSession,
        bridge: ChromeBridge,
        page: Any,
        job: Job,
        resume_cfg: ResumeProfileConfig,
        resume_pdf: Path,
        answers: dict[str, str],
        existing_app: Application | None = None,
    ) -> Application:
        submit_btn = page.get_by_role(
            "button", name=re.compile(r"submit|apply|send application|finish", re.I)
        )
        if await submit_btn.count() == 0:
            shot = await bridge.capture_screenshot(page, f"no_submit_job_{job.id}")
            job.status = JobStatus.NEEDS_HUMAN.value
            app = existing_app or Application(
                job_id=job.id,
                resume_id=resume_cfg.id,
                resume_path=str(resume_pdf),
                source_name=job.source_name,
            )
            app.status = ApplicationStatus.NEEDS_HUMAN.value
            app.answers_json = json.dumps(answers, indent=2)
            app.screenshot_path = shot
            app.human_reason = "Could not locate accessible Submit button; paused for human review."
            if existing_app is None:
                sess.add(app)
                await sess.flush()
            await self.db.add_human_item(
                sess,
                entity_type="application",
                entity_id=app.id,
                source_name=job.source_name,
                url=page.url,
                blocker_type="COMPLEX_PORTAL",
                reason=app.human_reason,
                screenshot_path=shot,
            )
            return app

        await submit_btn.first.click()
        await self._human_pause()

        post_blocker = await bridge.detect_human_blocker(page)
        shot = (
            await bridge.capture_screenshot(page, f"applied_job_{job.id}")
            if self.config.rules.application.save_screenshots
            else ""
        )
        if post_blocker.blocked:
            job.status = JobStatus.NEEDS_HUMAN.value
            app = existing_app or Application(
                job_id=job.id,
                resume_id=resume_cfg.id,
                resume_path=str(resume_pdf),
                source_name=job.source_name,
            )
            app.status = ApplicationStatus.NEEDS_HUMAN.value
            app.answers_json = json.dumps(answers, indent=2)
            app.screenshot_path = shot
            app.human_reason = post_blocker.reason
            if existing_app is None:
                sess.add(app)
                await sess.flush()
            await self.db.add_human_item(
                sess,
                entity_type="application",
                entity_id=app.id,
                source_name=job.source_name,
                url=page.url,
                blocker_type=post_blocker.blocker_type or "NEEDS_HUMAN",
                reason=post_blocker.reason,
                screenshot_path=shot,
            )
            return app

        now = utcnow()
        confirmation_text = ""
        try:
            confirmation_text = await page.evaluate(
                "() => document.body ? document.body.innerText.slice(0, 600) : ''"
            )
        except Exception:
            pass

        job.status = JobStatus.APPLIED.value
        app = existing_app or Application(
            job_id=job.id,
            resume_id=resume_cfg.id,
            resume_path=str(resume_pdf),
            source_name=job.source_name,
        )
        app.status = ApplicationStatus.SUBMITTED.value
        app.answers_json = json.dumps(answers, indent=2)
        app.screenshot_path = shot
        app.confirmation_text = confirmation_text
        app.applied_at = now
        if existing_app is None:
            sess.add(app)

        if job.company_id:
            company = await sess.get(Company, job.company_id)
            if company:
                company.last_applied_at = now
                cooldown_days = self.config.rules.companies.company_cooldown_days
                company.cooldown_until = now + timedelta(days=cooldown_days)

        await sess.flush()
        return app
