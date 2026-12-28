"""Unit tests for 4-resume PDF parsing, caching, scoring routing, and fit gates."""

from __future__ import annotations

from pathlib import Path

from conftest import write_minimal_pdf
from job_engine.config import AppConfig
from job_engine.matcher import JobMatcher, ResumeCache


def test_pdf_parsing_and_cache_invalidation(app_config: AppConfig) -> None:
    cache1 = ResumeCache(app_config)
    parsed1 = cache1.get_parsed_resumes()
    assert len(parsed1) == 4
    assert parsed1["backend"].from_cache is False
    assert "fastapi" in parsed1["backend"].matched_catalog_skills

    # Second instantiation should hit disk cache
    cache2 = ResumeCache(app_config)
    parsed2 = cache2.get_parsed_resumes()
    assert parsed2["backend"].from_cache is True

    # Modifying PDF invalidates SHA-256 cache entry
    backend_pdf = Path(parsed2["backend"].pdf_path)
    write_minimal_pdf(
        backend_pdf,
        [
            "Updated Backend Resume",
            "Skills: Python, FastAPI, Go, Kubernetes, PostgreSQL, Redis, Kafka, gRPC",
        ],
    )
    cache3 = ResumeCache(app_config)
    parsed3 = cache3.get_parsed_resumes()
    assert parsed3["backend"].from_cache is False
    assert "grpc" in parsed3["backend"].matched_catalog_skills


def test_four_resume_routing_selects_best_fit(app_config: AppConfig) -> None:
    matcher = JobMatcher(app_config)

    backend_res = matcher.score_job(
        role_title="Backend Engineer",
        jd_text=(
            "We need a Backend Engineer with 1-3 years experience in Python, FastAPI, "
            "PostgreSQL, Redis, Kafka, Docker, Kubernetes, Microservices, and REST APIs. "
            "Build low-latency distributed systems."
        ),
        location="Bengaluru, India",
        remote_type="hybrid",
        yoe_min=1.0,
        yoe_max=3.0,
    )
    assert backend_res.passed is True
    assert backend_res.best_resume_id == "backend"
    assert backend_res.best_score >= app_config.rules.matching.min_fit_score

    ai_res = matcher.score_job(
        role_title="Applied AI / LLM Engineer",
        jd_text=(
            "Seeking an AI Engineer experienced in Python, LLM agents, RAG pipelines, "
            "LangChain, PyTorch, Transformers, Vector Databases (Qdrant), Gemini/OpenAI APIs, "
            "NLP, and automated LLM evaluation harnesses."
        ),
        location="Remote",
        remote_type="remote",
        yoe_min=1.0,
        yoe_max=2.0,
    )
    assert ai_res.passed is True
    assert ai_res.best_resume_id == "ai_ml"
    assert ai_res.best_score >= app_config.rules.matching.min_fit_score

    fs_res = matcher.score_job(
        role_title="Full Stack Engineer",
        jd_text=(
            "Looking for a Full Stack Product Engineer skilled in TypeScript, React, Next.js, "
            "Node.js, Python, FastAPI, PostgreSQL, Tailwind CSS, HTML, CSS, and REST APIs."
        ),
        location="Bengaluru",
        remote_type="onsite",
        yoe_min=1.0,
        yoe_max=3.0,
    )
    assert fs_res.passed is True
    assert fs_res.best_resume_id == "fullstack"


def test_yoe_and_low_fit_and_exclusion_gates(app_config: AppConfig) -> None:
    matcher = JobMatcher(app_config)

    too_senior = matcher.score_job(
        role_title="Principal Backend Engineer",
        jd_text="Python FastAPI PostgreSQL Kafka Kubernetes 6+ years experience required.",
        location="Bengaluru",
        yoe_min=6.0,
    )
    assert too_senior.passed is False
    assert too_senior.skip_status == "SKIPPED_YOE"

    irrelevant = matcher.score_job(
        role_title="WordPress PHP Sales Executive",
        jd_text=(
            "Manage WordPress CMS plugins, PHP templates, SAP ABAP tickets, and cold calling "
            "outbound B2B sales deals on-site in Antarctica."
        ),
        location="Antarctica",
        remote_type="onsite",
        yoe_min=1.0,
    )
    assert irrelevant.passed is False
    assert irrelevant.skip_status == "SKIPPED_LOW_FIT"
    assert irrelevant.best_score < app_config.rules.matching.min_fit_score
