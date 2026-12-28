"""Module G1: Typer CLI for Job Application & Cold Outreach Engine."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Literal, Optional

import typer
import uvicorn
from rich.console import Console
from rich.table import Table

from job_engine.config import load_config
from job_engine.db import Database
from job_engine.mailer import GmailClient
from job_engine.orchestrator import PipelineOrchestrator
from job_engine.reporter import generate_daily_report, run_doctor

app = typer.Typer(
    name="job-engine",
    help="Config-driven, local-first Job Application & Anti-Ban Cold Outreach Engine.",
    no_args_is_help=True,
)
console = Console()


def _bootstrap(config_dir: Path | None = None):
    cfg = load_config(config_dir=config_dir)
    db = Database(cfg.database_url)
    return cfg, db


@app.command("run-discovery")
def cmd_run_discovery(
    source: Optional[str] = typer.Option(None, "--source", help="Filter to a single source name."),
    limit: Optional[int] = typer.Option(None, "--limit", help="Max open tabs/pages to inspect."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Allow scoring with placeholder PDFs."),
    config_dir: Optional[Path] = typer.Option(None, "--config-dir", help="Path to YAML configs."),
) -> None:
    """Attach to Chrome CDP, extract/dedupe jobs, and score across configured resumes."""
    cfg, db = _bootstrap(config_dir)

    async def _run():
        try:
            orch = PipelineOrchestrator(cfg, db)
            return await orch.run_discovery(source_filter=source, limit=limit, dry_run=dry_run)
        finally:
            await db.close()

    res = asyncio.run(_run())
    console.print_json(json.dumps(res, default=str))


@app.command("run-apply")
def cmd_run_apply(
    mode: Literal["draft", "live"] = typer.Option("draft", "--mode", help="draft (review queue) or live (submit)."),
    limit: Optional[int] = typer.Option(None, "--limit", help="Max matched jobs to process."),
    config_dir: Optional[Path] = typer.Option(None, "--config-dir", help="Path to YAML configs."),
) -> None:
    """Fill matched job applications via accessibility-tree DOM inspection."""
    cfg, db = _bootstrap(config_dir)

    async def _run():
        try:
            orch = PipelineOrchestrator(cfg, db)
            return await orch.run_apply(mode=mode, limit=limit)
        finally:
            await db.close()

    res = asyncio.run(_run())
    console.print_json(json.dumps(res, default=str))


@app.command("run-outreach")
def cmd_run_outreach(
    mode: Literal["draft", "live"] = typer.Option("draft", "--mode", help="draft (Gmail drafts) or live (drip-paced send)."),
    config_dir: Optional[Path] = typer.Option(None, "--config-dir", help="Path to YAML configs."),
) -> None:
    """Discover & verify HR contacts, sync replies/bounces, and draft/send outreach."""
    cfg, db = _bootstrap(config_dir)

    async def _run():
        try:
            orch = PipelineOrchestrator(cfg, db)
            return await orch.run_outreach(mode=mode)
        finally:
            await db.close()

    res = asyncio.run(_run())
    console.print_json(json.dumps(res, default=str))


@app.command("run-all")
def cmd_run_all(
    mode: Literal["draft", "live"] = typer.Option("draft", "--mode", help="draft or live mode."),
    source: Optional[str] = typer.Option(None, "--source", help="Optional source filter."),
    config_dir: Optional[Path] = typer.Option(None, "--config-dir", help="Path to YAML configs."),
) -> None:
    """Run full pipeline: discovery -> 4-resume matching -> apply -> HR outreach -> daily report."""
    cfg, db = _bootstrap(config_dir)

    async def _run():
        try:
            orch = PipelineOrchestrator(cfg, db)
            return await orch.run_all(mode=mode, source_filter=source)
        finally:
            await db.close()

    res = asyncio.run(_run())
    console.print_json(json.dumps(res, default=str))


@app.command("doctor")
def cmd_doctor(
    config_dir: Optional[Path] = typer.Option(None, "--config-dir", help="Path to YAML configs."),
) -> None:
    """Validate configs, resume PDFs, SQLite DB, Chrome CDP, and Gmail OAuth2 health."""
    cfg, db = _bootstrap(config_dir)

    async def _run():
        try:
            return await run_doctor(cfg, db)
        finally:
            await db.close()

    result = asyncio.run(_run())
    table = Table(title="Job Engine Doctor")
    table.add_column("Component", style="cyan")
    table.add_column("Status", style="bold")
    table.add_column("Details")

    for chk in result["checks"]:
        color = {"OK": "green", "WARN": "yellow", "FAIL": "red"}.get(chk["status"], "white")
        table.add_row(chk["component"], f"[{color}]{chk['status']}[/{color}]", chk["detail"])

    console.print(table)
    if not result["healthy"]:
        raise typer.Exit(code=1)


@app.command("report")
def cmd_report(
    date: Optional[str] = typer.Option(None, "--date", help="Date in YYYY-MM-DD format."),
    config_dir: Optional[Path] = typer.Option(None, "--config-dir", help="Path to YAML configs."),
) -> None:
    """Generate daily Markdown digest in /reports/YYYY-MM-DD.md."""
    cfg, db = _bootstrap(config_dir)

    async def _run():
        try:
            await db.init_db()
            return await generate_daily_report(cfg, db, target_date=date)
        finally:
            await db.close()

    report_path, content = asyncio.run(_run())
    console.print(f"[green]Report written to:[/green] {report_path}")
    console.print(content)


@app.command("gmail-auth")
def cmd_gmail_auth(
    config_dir: Optional[Path] = typer.Option(None, "--config-dir", help="Path to YAML configs."),
) -> None:
    """Run one-time interactive Gmail API OAuth2 authorization flow."""
    cfg = load_config(config_dir=config_dir)
    client = GmailClient(cfg)
    client.authenticate(interactive=True)
    console.print(f"[green]Gmail OAuth2 token saved to:[/green] {cfg.env.gmail_token_file}")


@app.command("dashboard")
def cmd_dashboard(
    host: Optional[str] = typer.Option(None, "--host", help="Bind host."),
    port: Optional[int] = typer.Option(None, "--port", help="Bind port."),
    config_dir: Optional[Path] = typer.Option(None, "--config-dir", help="Path to YAML configs."),
) -> None:
    """Launch the local dark-mode FastAPI review dashboard."""
    cfg = load_config(config_dir=config_dir)
    from job_engine.dashboard.app import create_dashboard_app

    fastapi_app = create_dashboard_app(config=cfg)
    uvicorn.run(
        fastapi_app,
        host=host or cfg.env.dashboard_host,
        port=port or cfg.env.dashboard_port,
    )


if __name__ == "__main__":
    app()
