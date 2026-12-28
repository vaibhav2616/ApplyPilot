"""Tests for Pydantic config loading, template validation, and blacklist merging."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from job_engine.config import load_config


def test_repo_template_configs_load_cleanly() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(
        config_dir=repo_root / "config",
        env_file=repo_root / ".env.example",
        base_dir=repo_root,
    )
    assert len(cfg.resumes.resumes) == 4
    assert cfg.rules.matching.min_fit_score == 75.0
    assert cfg.rules.companies.company_cooldown_days == 90
    assert cfg.rules.companies.max_hr_contacts_per_company == 1
    assert cfg.outreach.sending.mode == "draft_only"
    assert cfg.outreach.bounce_circuit_breaker.max_bounce_rate == 0.03


def test_blacklist_merges_yaml_and_rules(isolated_workspace: Path) -> None:
    rules_file = isolated_workspace / "config" / "rules.yaml"
    data = yaml.safe_load(rules_file.read_text(encoding="utf-8"))
    data["companies"]["company_blacklist"] = ["shady-agency.io", "Bad Consulting LLC"]
    rules_file.write_text(yaml.safe_dump(data), encoding="utf-8")

    cfg = load_config(
        config_dir=isolated_workspace / "config",
        env_file=isolated_workspace / ".env",
        base_dir=isolated_workspace,
    )
    assert cfg.is_company_blacklisted("Example Blocked Corp", "example-blocked-corp.com")
    assert cfg.is_company_blacklisted("Sub", "jobs.shady-agency.io")
    assert cfg.is_company_blacklisted("Bad Consulting LLC", "unknown.local")
    assert not cfg.is_company_blacklisted("Good Startup", "goodstartup.io")


def test_invalid_matching_weights_rejected(isolated_workspace: Path) -> None:
    rules_file = isolated_workspace / "config" / "rules.yaml"
    data = yaml.safe_load(rules_file.read_text(encoding="utf-8"))
    data["matching"]["weights"]["skill_overlap"] = 0.99  # sum != 1.0
    rules_file.write_text(yaml.safe_dump(data), encoding="utf-8")

    with pytest.raises(ValidationError):
        load_config(
            config_dir=isolated_workspace / "config",
            env_file=isolated_workspace / ".env",
            base_dir=isolated_workspace,
        )


def test_invalid_outreach_caps_rejected(isolated_workspace: Path) -> None:
    outreach_file = isolated_workspace / "config" / "outreach.yaml"
    data = yaml.safe_load(outreach_file.read_text(encoding="utf-8"))
    data["sending"]["hourly_cap"] = 50
    data["sending"]["daily_cold_email_cap"] = 10  # hourly > daily invalid
    outreach_file.write_text(yaml.safe_dump(data), encoding="utf-8")

    with pytest.raises(ValidationError):
        load_config(
            config_dir=isolated_workspace / "config",
            env_file=isolated_workspace / ".env",
            base_dir=isolated_workspace,
        )
