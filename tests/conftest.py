"""Shared pytest fixtures and minimal PDF builder for offline unit tests."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from job_engine.config import AppConfig, load_config
from job_engine.db import Database

REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_CONFIG_DIR = REPO_ROOT / "config"


def write_minimal_pdf(path: Path, lines: list[str]) -> None:
    """Create a valid single-page PDF containing readable text for pdfplumber."""
    path.parent.mkdir(parents=True, exist_ok=True)
    escaped = [
        line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") for line in lines
    ]
    text_ops = ["BT", "/F1 11 Tf", "50 750 Td"]
    for idx, line in enumerate(escaped):
        if idx > 0:
            text_ops.append("0 -16 Td")
        text_ops.append(f"({line}) Tj")
    text_ops.append("ET")
    stream_bytes = "\n".join(text_ops).encode("latin-1", errors="replace")

    objects: list[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n",
        (
            f"4 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"\nendstream\nendobj\n"
        ),
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]

    buf = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(buf))
        buf.extend(obj)

    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "ascii"
        )
    )
    path.write_bytes(bytes(buf))


@pytest.fixture()
def isolated_workspace(tmp_path: Path) -> Path:
    """Create an isolated temporary project root with copied /config templates and 4 real PDFs."""
    cfg_dir = tmp_path / "config"
    shutil.copytree(REPO_CONFIG_DIR, cfg_dir)
    resumes_dir = tmp_path / "resumes"
    resumes_dir.mkdir(parents=True, exist_ok=True)

    write_minimal_pdf(
        resumes_dir / "resume_backend.pdf",
        [
            "Candidate Backend Engineer",
            "Skills: Python, FastAPI, Django, PostgreSQL, Redis, Kafka, Docker, Kubernetes, Microservices, REST API, SQL, Distributed Systems, Asyncio",
            "Experience: Built low-latency FastAPI microservices handling 50k rpm with PostgreSQL, Redis caching, and Kafka consumers.",
        ],
    )
    write_minimal_pdf(
        resumes_dir / "resume_ai_ml.pdf",
        [
            "Candidate AI ML Engineer",
            "Skills: Python, LLM, RAG, LangChain, PyTorch, Transformers, Vector Database, Qdrant, OpenAI, Gemini, FastAPI, Agents, NLP, Evaluation",
            "Experience: Shipped production RAG and tool-calling agent pipelines using Qdrant, PyTorch, and evaluation harnesses.",
        ],
    )
    write_minimal_pdf(
        resumes_dir / "resume_fullstack.pdf",
        [
            "Candidate Full Stack Engineer",
            "Skills: TypeScript, React, Next.js, Node.js, Python, FastAPI, PostgreSQL, Tailwind, REST API, JavaScript, HTML, CSS",
            "Experience: Built end-to-end SaaS dashboards in React, Next.js, TypeScript, and FastAPI backends.",
        ],
    )
    write_minimal_pdf(
        resumes_dir / "resume_general_sde.pdf",
        [
            "Candidate Software Development Engineer",
            "Skills: Data Structures, Algorithms, Python, Java, C++, System Design, SQL, Object Oriented, Git, Linux, Testing, Docker",
            "Experience: Solved complex algorithmic problems and delivered modular backend services with automated unit tests.",
        ],
    )

    env_path = tmp_path / ".env"
    env_path.write_text(
        "JOB_ENGINE_CONFIG_DIR=./config\n"
        "JOB_ENGINE_DATA_DIR=./data\n"
        "JOB_ENGINE_ARTIFACTS_DIR=./artifacts\n"
        "JOB_ENGINE_REPORTS_DIR=./reports\n"
        "DATABASE_URL=sqlite+aiosqlite:///./data/test_engine.db\n"
        "GMAIL_SENDER_EMAIL=candidate@gmail.com\n",
        encoding="utf-8",
    )
    return tmp_path


@pytest.fixture()
def app_config(isolated_workspace: Path) -> AppConfig:
    return load_config(
        config_dir=isolated_workspace / "config",
        env_file=isolated_workspace / ".env",
        base_dir=isolated_workspace,
    )


@pytest.fixture()
async def db(app_config: AppConfig) -> Database:
    database = Database(app_config.database_url)
    await database.init_db()
    yield database
    await database.close()
