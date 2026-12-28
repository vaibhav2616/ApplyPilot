"""Module C: 4-Resume PDF Parser, Cache, Scorer & Fit Gate."""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pdfplumber

from job_engine.config import AppConfig, ResumeProfileConfig

SKILL_ALIASES: dict[str, set[str]] = {
    "python": {"python", "py", "python3"},
    "fastapi": {"fastapi"},
    "django": {"django", "drf"},
    "postgresql": {"postgresql", "postgres", "psql"},
    "redis": {"redis"},
    "kafka": {"kafka", "apache kafka"},
    "docker": {"docker", "containers"},
    "kubernetes": {"kubernetes", "k8s"},
    "microservices": {"microservices", "microservice"},
    "rest api": {"rest api", "restful", "rest apis", "rest"},
    "grpc": {"grpc"},
    "sql": {"sql", "t-sql", "pl/sql"},
    "distributed systems": {"distributed systems", "distributed system"},
    "asyncio": {"asyncio", "async/await"},
    "sqlalchemy": {"sqlalchemy"},
    "llm": {"llm", "llms", "large language model", "large language models"},
    "rag": {"rag", "retrieval augmented generation", "retrieval-augmented generation"},
    "langchain": {"langchain", "langgraph"},
    "pytorch": {"pytorch", "torch"},
    "transformers": {"transformers", "huggingface"},
    "vector database": {"vector database", "vector db", "qdrant", "pgvector", "faiss", "pinecone"},
    "agents": {"agents", "agentic", "ai agents", "tool calling"},
    "typescript": {"typescript", "ts"},
    "javascript": {"javascript", "js", "ecmascript"},
    "react": {"react", "reactjs", "react.js"},
    "next.js": {"next.js", "nextjs"},
    "node.js": {"node.js", "nodejs", "node"},
    "tailwind": {"tailwind", "tailwindcss"},
    "data structures": {"data structures", "dsa"},
    "algorithms": {"algorithms", "algorithm"},
    "system design": {"system design", "hld", "lld"},
    "testing": {"testing", "pytest", "unit testing", "tdd"},
    "aws": {"aws", "amazon web services"},
    "gcp": {"gcp", "google cloud"},
    "ci/cd": {"ci/cd", "cicd", "github actions"},
    "go": {"golang", "go"},
    "java": {"java"},
    "c++": {"c++", "cpp"},
}

_WORD_RE = re.compile(r"[a-z0-9][a-z0-9\+\#\.\-/]*")


@dataclass(slots=True)
class ParsedResume:
    resume_id: str
    archetype: str
    label: str
    pdf_path: str
    file_sha256: str
    raw_text: str
    tokens: set[str]
    matched_catalog_skills: set[str]
    from_cache: bool = False


@dataclass(slots=True)
class ResumeScoreDetail:
    resume_id: str
    archetype: str
    total_score: float
    skill_score: float
    experience_score: float
    location_score: float
    project_score: float
    exclusion_penalty: float
    matched_skills: list[str] = field(default_factory=list)
    missing_primary_skills: list[str] = field(default_factory=list)
    matched_exclusions: list[str] = field(default_factory=list)


@dataclass(slots=True)
class MatchResult:
    passed: bool
    skip_status: str
    skip_reason: str
    best_resume_id: str | None
    best_score: float
    rationale: str
    best_detail: ResumeScoreDetail | None
    all_details: list[ResumeScoreDetail] = field(default_factory=list)


def tokenize_text(text: str) -> set[str]:
    return {t.lower() for t in _WORD_RE.findall((text or "").lower()) if len(t) > 1}


def _phrase_present(text_lower: str, tokens: set[str], term: str) -> bool:
    norm = term.strip().lower()
    if not norm:
        return False
    variants = SKILL_ALIASES.get(norm, {norm})
    for variant in variants:
        if " " in variant or "/" in variant or "-" in variant or "+" in variant or "." in variant:
            pattern = r"(?<![a-z0-9])" + re.escape(variant) + r"(?![a-z0-9])"
            if re.search(pattern, text_lower):
                return True
        else:
            if variant in tokens:
                return True
            pattern = r"(?<![a-z0-9])" + re.escape(variant) + r"(?![a-z0-9])"
            if re.search(pattern, text_lower):
                return True
    return False


def extract_text_from_pdf(pdf_path: Path) -> str:
    """Extract text from all pages of a PDF using pdfplumber."""
    chunks: list[str] = []
    with pdfplumber.open(str(pdf_path)) as pdf:
        for page in pdf.pages:
            text = page.extract_text() or ""
            if text.strip():
                chunks.append(text)
    return "\n".join(chunks).strip()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest()


class ResumeCache:
    """Loads, parses once, and caches structured resume profiles on disk."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.cache_path = config.data_dir / "resume_cache.json"
        self._memory: dict[str, ParsedResume] = {}

    def _load_disk_cache(self) -> dict[str, Any]:
        if not self.cache_path.exists():
            return {}
        try:
            return json.loads(self.cache_path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_disk_cache(self, data: dict[str, Any]) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def get_parsed_resumes(self, allow_missing_pdf: bool = False) -> dict[str, ParsedResume]:
        disk = self._load_disk_cache()
        updated_disk = dict(disk)
        dirty = False
        parsed_map: dict[str, ParsedResume] = {}

        for r in self.config.resumes.resumes:
            if r.id in self._memory:
                parsed_map[r.id] = self._memory[r.id]
                continue

            pdf_file = self.config.resolve_path(r.pdf_path)
            if not pdf_file.exists():
                if not allow_missing_pdf:
                    raise FileNotFoundError(
                        f"Configured resume PDF for '{r.id}' not found at {pdf_file}"
                    )
                fallback_text = " ".join(
                    [*r.target_titles, *r.primary_keywords, *r.secondary_keywords, r.experience_focus]
                )
                tokens = tokenize_text(fallback_text)
                parsed = ParsedResume(
                    resume_id=r.id,
                    archetype=r.archetype,
                    label=r.label,
                    pdf_path=str(pdf_file),
                    file_sha256="missing",
                    raw_text=fallback_text,
                    tokens=tokens,
                    matched_catalog_skills={k.lower() for k in (*r.primary_keywords, *r.secondary_keywords)},
                    from_cache=False,
                )
                self._memory[r.id] = parsed
                parsed_map[r.id] = parsed
                continue

            file_hash = _sha256_file(pdf_file)
            cached = disk.get(r.id)
            if cached and cached.get("file_sha256") == file_hash:
                parsed = ParsedResume(
                    resume_id=r.id,
                    archetype=r.archetype,
                    label=r.label,
                    pdf_path=str(pdf_file),
                    file_sha256=file_hash,
                    raw_text=cached["raw_text"],
                    tokens=set(cached["tokens"]),
                    matched_catalog_skills=set(cached["matched_catalog_skills"]),
                    from_cache=True,
                )
            else:
                raw_text = extract_text_from_pdf(pdf_file)
                tokens = tokenize_text(raw_text)
                lower_text = raw_text.lower()
                catalog = {
                    kw.lower()
                    for kw in (*r.primary_keywords, *r.secondary_keywords, *SKILL_ALIASES.keys())
                    if _phrase_present(lower_text, tokens, kw)
                }
                parsed = ParsedResume(
                    resume_id=r.id,
                    archetype=r.archetype,
                    label=r.label,
                    pdf_path=str(pdf_file),
                    file_sha256=file_hash,
                    raw_text=raw_text,
                    tokens=tokens,
                    matched_catalog_skills=catalog,
                    from_cache=False,
                )
                updated_disk[r.id] = {
                    "file_sha256": file_hash,
                    "raw_text": raw_text,
                    "tokens": sorted(tokens),
                    "matched_catalog_skills": sorted(catalog),
                }
                dirty = True

            self._memory[r.id] = parsed
            parsed_map[r.id] = parsed

        if dirty:
            self._save_disk_cache(updated_disk)
        return parsed_map


class JobMatcher:
    """Scores JDs (0-100) across all configured resumes and enforces the fit gate."""

    def __init__(self, config: AppConfig, cache: ResumeCache | None = None) -> None:
        self.config = config
        self.cache = cache or ResumeCache(config)

    def _score_experience(self, yoe_min: float | None, yoe_max: float | None) -> float:
        cand_yoe = self.config.profile.experience.total_yoe
        tol = self.config.rules.matching.yoe_tolerance_years
        if yoe_min is None and yoe_max is None:
            return 85.0
        req_min = yoe_min if yoe_min is not None else 0.0
        if cand_yoe >= req_min:
            if yoe_max is not None and cand_yoe > yoe_max + 2.0:
                return 75.0
            return 100.0
        gap = req_min - cand_yoe
        if gap <= tol and tol > 0:
            return max(40.0, 100.0 - (gap / tol) * 55.0)
        return max(0.0, 40.0 - gap * 20.0)

    def _score_location(self, location: str, remote_type: str) -> float:
        prefs = self.config.profile.preferences
        loc_lower = (location or "").lower()
        if remote_type == "remote" and prefs.open_to_remote:
            return 100.0
        if any(p.lower() in loc_lower for p in prefs.preferred_locations):
            return 100.0
        if not loc_lower:
            return 75.0
        if prefs.open_to_relocation:
            country = self.config.profile.personal.country.lower()
            if country in loc_lower or remote_type == "hybrid":
                return 80.0
            return 60.0
        return 25.0

    def _score_single_resume(
        self,
        resume_cfg: ResumeProfileConfig,
        parsed: ParsedResume,
        role_title: str,
        jd_text: str,
        location: str,
        remote_type: str,
        yoe_min: float | None,
        yoe_max: float | None,
    ) -> ResumeScoreDetail:
        combined_text = f"{role_title}\n{jd_text}"
        lower_text = combined_text.lower()
        jd_tokens = tokenize_text(combined_text)
        title_lower = role_title.lower()

        # 1. Skill overlap: evaluate JD-relevant keywords & parsed PDF skills
        jd_primary_hits = [
            kw for kw in resume_cfg.primary_keywords if _phrase_present(lower_text, jd_tokens, kw)
        ]
        jd_secondary_hits = [
            kw for kw in resume_cfg.secondary_keywords if _phrase_present(lower_text, jd_tokens, kw)
        ]

        # Count how many skills from ANY resume catalog appear in the JD so JDs with
        # fewer total keywords aren't unfairly penalized vs long JDs.
        all_known_skills: set[str] = set(SKILL_ALIASES.keys())
        for rc in self.config.resumes.resumes:
            all_known_skills.update(k.lower() for k in rc.primary_keywords)
            all_known_skills.update(k.lower() for k in rc.secondary_keywords)
        jd_skills = {
            sk for sk in all_known_skills if _phrase_present(lower_text, jd_tokens, sk)
        }

        resume_skills = {
            *(k.lower() for k in resume_cfg.primary_keywords),
            *(k.lower() for k in resume_cfg.secondary_keywords),
            *parsed.matched_catalog_skills,
        }

        if jd_skills:
            # Weight primary keywords of this resume 1.5x when they match JD requirements
            weighted_hits = 0.0
            for sk in jd_skills:
                if sk in resume_skills:
                    weighted_hits += 1.5 if sk in {k.lower() for k in resume_cfg.primary_keywords} else 1.0
            denom = max(len(jd_skills), 1) * 1.15
            skill_score = min(100.0, (weighted_hits / denom) * 100.0)
        else:
            total_cfg_kw = len(resume_cfg.primary_keywords) * 2 + len(resume_cfg.secondary_keywords)
            raw_hits = len(jd_primary_hits) * 2 + len(jd_secondary_hits)
            skill_score = min(100.0, (raw_hits / max(total_cfg_kw * 0.4, 1.0)) * 100.0)

        # Title archetype alignment bonus inside skill/project blend
        title_match = any(t.lower() in title_lower or title_lower in t.lower() for t in resume_cfg.target_titles)
        if title_match:
            skill_score = min(100.0, skill_score + 10.0)

        # 2. Experience alignment
        exp_score = self._score_experience(yoe_min, yoe_max)

        # 3. Location / remote match
        loc_score = self._score_location(location, remote_type)

        # 4. Project & PDF content relevance (cosine-like token overlap + focus keywords)
        resume_rich_tokens = parsed.tokens | tokenize_text(
            f"{resume_cfg.experience_focus} {' '.join(resume_cfg.target_titles)}"
        )
        # Filter stopwords/very short words cleanly
        meaningful_jd = {t for t in jd_tokens if len(t) >= 3}
        meaningful_res = {t for t in resume_rich_tokens if len(t) >= 3}
        if meaningful_jd and meaningful_res:
            overlap_count = len(meaningful_jd & meaningful_res)
            cosine = overlap_count / math.sqrt(len(meaningful_jd) * min(len(meaningful_res), 180))
            project_score = min(100.0, cosine * 165.0 + (12.0 if title_match else 0.0))
        else:
            project_score = 50.0

        # 5. Exclusion keyword penalty
        matched_exclusions = [
            ex for ex in resume_cfg.exclusion_keywords if _phrase_present(lower_text, jd_tokens, ex)
        ]
        exclusion_penalty = 0.0
        for ex in matched_exclusions:
            if ex.lower() in title_lower:
                exclusion_penalty += 35.0
            else:
                exclusion_penalty += 15.0

        weights = self.config.rules.matching.weights
        weighted_total = (
            skill_score * weights.skill_overlap
            + exp_score * weights.experience_alignment
            + loc_score * weights.location_match
            + project_score * weights.project_relevance
        ) - exclusion_penalty

        total_score = round(max(0.0, min(100.0, weighted_total)), 2)
        missing_primary = [
            kw for kw in resume_cfg.primary_keywords if kw not in jd_primary_hits and _phrase_present(lower_text, jd_tokens, kw)
        ]
        if not missing_primary:
            missing_primary = [sk for sk in sorted(jd_skills) if sk not in resume_skills][:5]

        matched_skills = sorted({*(k.lower() for k in jd_primary_hits), *(k.lower() for k in jd_secondary_hits), *(jd_skills & resume_skills)})

        return ResumeScoreDetail(
            resume_id=resume_cfg.id,
            archetype=resume_cfg.archetype,
            total_score=total_score,
            skill_score=round(skill_score, 1),
            experience_score=round(exp_score, 1),
            location_score=round(loc_score, 1),
            project_score=round(project_score, 1),
            exclusion_penalty=round(exclusion_penalty, 1),
            matched_skills=matched_skills,
            missing_primary_skills=missing_primary[:6],
            matched_exclusions=matched_exclusions,
        )

    def score_job(
        self,
        role_title: str,
        jd_text: str,
        location: str = "",
        remote_type: str = "unknown",
        yoe_min: float | None = None,
        yoe_max: float | None = None,
        allow_missing_pdf: bool = False,
    ) -> MatchResult:
        """Score a JD against all configured resumes and apply YOE & fit-score gates."""
        max_yoe = self.config.rules.matching.max_yoe_allowed
        if yoe_min is not None and yoe_min > max_yoe:
            reason = (
                f"Required minimum YOE ({yoe_min:.1f}) exceeds max_yoe_allowed ({max_yoe:.1f})."
            )
            return MatchResult(
                passed=False,
                skip_status="SKIPPED_YOE",
                skip_reason=reason,
                best_resume_id=None,
                best_score=0.0,
                rationale=reason,
                best_detail=None,
                all_details=[],
            )

        parsed_resumes = self.cache.get_parsed_resumes(allow_missing_pdf=allow_missing_pdf)
        details: list[ResumeScoreDetail] = []
        for rc in self.config.resumes.resumes:
            parsed = parsed_resumes[rc.id]
            details.append(
                self._score_single_resume(
                    resume_cfg=rc,
                    parsed=parsed,
                    role_title=role_title,
                    jd_text=jd_text,
                    location=location,
                    remote_type=remote_type,
                    yoe_min=yoe_min,
                    yoe_max=yoe_max,
                )
            )

        details.sort(key=lambda d: d.total_score, reverse=True)
        best = details[0]
        min_fit = self.config.rules.matching.min_fit_score
        passed = best.total_score >= min_fit

        runner_up = f"; runner-up '{details[1].resume_id}' ({details[1].total_score:.1f}/100)" if len(details) > 1 else ""
        matched_preview = ", ".join(best.matched_skills[:8]) or "none"
        missing_preview = ", ".join(best.missing_primary_skills[:5]) or "none"
        rationale = (
            f"Best fit '{best.resume_id}' ({best.archetype}) scored {best.total_score:.1f}/100 "
            f"[skills={best.skill_score}, exp={best.experience_score}, loc={best.location_score}, proj={best.project_score}]. "
            f"Matched: [{matched_preview}]; gaps: [{missing_preview}]{runner_up}."
        )
        if best.matched_exclusions:
            rationale += f" Exclusion penalty applied for: {', '.join(best.matched_exclusions)}."

        skip_status = "MATCHED" if passed else "SKIPPED_LOW_FIT"
        skip_reason = (
            ""
            if passed
            else f"Best score {best.total_score:.1f} is below min_fit_score ({min_fit:.1f})."
        )

        return MatchResult(
            passed=passed,
            skip_status=skip_status,
            skip_reason=skip_reason,
            best_resume_id=best.resume_id,
            best_score=best.total_score,
            rationale=rationale,
            best_detail=best,
            all_details=details,
        )
