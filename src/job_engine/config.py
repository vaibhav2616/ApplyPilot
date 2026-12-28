"""Strict Pydantic v2 configuration loader for YAML configs and .env settings."""

from __future__ import annotations

import os
from datetime import time
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from dotenv import dotenv_values
from pydantic import BaseModel, Field, field_validator, model_validator


class EnvSettings(BaseModel):
    """Runtime settings populated strictly from `.env` and environment variables."""

    job_engine_config_dir: Path = Path("./config")
    job_engine_data_dir: Path = Path("./data")
    job_engine_artifacts_dir: Path = Path("./artifacts")
    job_engine_reports_dir: Path = Path("./reports")
    database_url: str = "sqlite+aiosqlite:///./data/job_engine.db"

    chrome_cdp_url: str = "http://localhost:9222"

    gmail_credentials_file: Path = Path("./secrets/gmail_credentials.json")
    gmail_token_file: Path = Path("./secrets/gmail_token.json")
    gmail_sender_email: str = ""

    apollo_api_key: str = ""
    hunter_api_key: str = ""
    rocketreach_api_key: str = ""

    llm_api_key: str = ""
    llm_base_url: str = "https://api.openai.com/v1"
    llm_model: str = "gpt-4o-mini"

    smtp_verify_enabled: bool = False
    smtp_verify_helo_domain: str = "example.com"
    smtp_verify_from_email: str = "verify@example.com"

    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = Field(default=8765, ge=1, le=65535)
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> "EnvSettings":
        values: dict[str, Any] = {}
        if env_file and env_file.exists():
            raw_dotenv = dotenv_values(env_file)
            for k, v in raw_dotenv.items():
                if v is not None:
                    values[k.lower()] = v
        for field_name in cls.model_fields:
            env_key = field_name.upper()
            if env_key in os.environ:
                values[field_name] = os.environ[env_key]
        return cls.model_validate(values)


class PersonalInfo(BaseModel):
    full_name: str
    first_name: str
    last_name: str
    email: str
    phone: str
    city: str
    state: str = ""
    country: str
    current_location: str
    headline: str = ""


class ProfileLinks(BaseModel):
    linkedin: str = ""
    github: str = ""
    portfolio: str = ""
    leetcode: str = ""
    twitter: str = ""


class EducationInfo(BaseModel):
    degree: str
    institution: str
    graduation_year: int = Field(ge=1980, le=2040)
    cgpa: str = ""
    cgpa_numeric: float = Field(default=0.0, ge=0.0)
    cgpa_scale: float = Field(default=10.0, gt=0.0)


class ExperienceInfo(BaseModel):
    total_yoe: float = Field(ge=0.0)
    current_title: str = ""
    current_company: str = ""
    notice_period_days: int = Field(ge=0)
    notice_period_text: str = ""
    serving_notice_period: bool = False
    immediate_joiner: bool = False
    current_ctc_lpa: float = Field(default=0.0, ge=0.0)
    expected_ctc_lpa: float = Field(default=0.0, ge=0.0)
    currency: str = "INR"
    current_ctc_formatted: str = ""
    expected_ctc_formatted: str = ""


class PreferencesInfo(BaseModel):
    preferred_locations: list[str] = Field(default_factory=list)
    open_to_remote: bool = True
    open_to_hybrid: bool = True
    open_to_onsite: bool = True
    open_to_relocation: bool = True
    willing_to_relocate_text: str = ""


class WorkAuthorizationInfo(BaseModel):
    country_of_citizenship: str
    authorized_countries: list[str] = Field(default_factory=list)
    authorized_to_work_text: str = ""
    requires_visa_sponsorship: bool = False
    visa_sponsorship_text: str = ""


class QAItem(BaseModel):
    id: str
    patterns: list[str] = Field(min_length=1)
    answer: str


class ProfileConfig(BaseModel):
    personal: PersonalInfo
    links: ProfileLinks = Field(default_factory=ProfileLinks)
    education: EducationInfo
    experience: ExperienceInfo
    preferences: PreferencesInfo = Field(default_factory=PreferencesInfo)
    work_authorization: WorkAuthorizationInfo
    qa_bank: list[QAItem] = Field(default_factory=list)


class ResumeProfileConfig(BaseModel):
    id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    archetype: str = Field(min_length=1)
    pdf_path: str = Field(min_length=1)
    target_titles: list[str] = Field(default_factory=list)
    primary_keywords: list[str] = Field(min_length=1)
    secondary_keywords: list[str] = Field(default_factory=list)
    exclusion_keywords: list[str] = Field(default_factory=list)
    experience_focus: str = ""
    pitch_angle: str = ""


class ResumesConfig(BaseModel):
    resumes: list[ResumeProfileConfig] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_unique_ids(self) -> "ResumesConfig":
        ids = [r.id for r in self.resumes]
        if len(ids) != len(set(ids)):
            raise ValueError("Resume IDs in resumes.yaml must be unique.")
        return self


class SearchFilters(BaseModel):
    keywords: list[str] = Field(default_factory=list)
    locations: list[str] = Field(default_factory=list)
    remote_only: bool = False
    posted_within_days: int = Field(default=14, ge=1, le=365)


class SourceConfig(BaseModel):
    name: str = Field(min_length=1)
    enabled: bool = True
    portal_type: str = Field(min_length=1)
    daily_scrape_cap: int = Field(ge=0)
    daily_apply_cap: int = Field(ge=0)
    url_patterns: list[str] = Field(default_factory=list)
    board_urls: list[str] = Field(default_factory=list)
    search_filters: SearchFilters = Field(default_factory=SearchFilters)


class DiscoverySettings(BaseModel):
    read_open_chrome_tabs: bool = True
    navigate_configured_urls: bool = False
    max_pages_per_source_per_run: int = Field(default=10, ge=1)
    page_load_timeout_ms: int = Field(default=25000, ge=1000)


class SourcesConfig(BaseModel):
    discovery: DiscoverySettings = Field(default_factory=DiscoverySettings)
    sources: list[SourceConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_unique_names(self) -> "SourcesConfig":
        names = [s.name for s in self.sources]
        if len(names) != len(set(names)):
            raise ValueError("Source names in sources.yaml must be unique.")
        return self

    def get_source(self, name: str) -> SourceConfig | None:
        lower = name.lower()
        for src in self.sources:
            if src.name.lower() == lower:
                return src
        return None


class SendingSettings(BaseModel):
    mode: Literal["draft_only", "auto_send"] = "draft_only"
    daily_cold_email_cap: int = Field(ge=1, le=100)
    hourly_cap: int = Field(ge=1, le=50)
    min_jitter_seconds: int = Field(ge=0)
    max_jitter_seconds: int = Field(ge=0)
    attach_resume_pdf: bool = False
    include_portfolio_link: bool = True

    @model_validator(mode="after")
    def validate_jitter_bounds(self) -> "SendingSettings":
        if self.min_jitter_seconds > self.max_jitter_seconds:
            raise ValueError("min_jitter_seconds must be <= max_jitter_seconds")
        if self.hourly_cap > self.daily_cold_email_cap:
            raise ValueError("hourly_cap cannot exceed daily_cold_email_cap")
        return self


class ActiveWindowSettings(BaseModel):
    timezone: str = "Asia/Kolkata"
    allowed_days: list[Literal["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]]
    start_time: str
    end_time: str

    @field_validator("timezone")
    @classmethod
    def validate_tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Unknown timezone: {v}") from exc
        return v

    @field_validator("start_time", "end_time")
    @classmethod
    def validate_hhmm(cls, v: str) -> str:
        parts = v.split(":")
        if len(parts) != 2:
            raise ValueError(f"Time must be HH:MM, got {v!r}")
        time(hour=int(parts[0]), minute=int(parts[1]))
        return v

    @model_validator(mode="after")
    def validate_window_order(self) -> "ActiveWindowSettings":
        sh, sm = map(int, self.start_time.split(":"))
        eh, em = map(int, self.end_time.split(":"))
        if time(sh, sm) >= time(eh, em):
            raise ValueError("active_window start_time must be earlier than end_time")
        return self

    def start_as_time(self) -> time:
        h, m = map(int, self.start_time.split(":"))
        return time(h, m)

    def end_as_time(self) -> time:
        h, m = map(int, self.end_time.split(":"))
        return time(h, m)


class FollowupSettings(BaseModel):
    enabled: bool = True
    max_followups: int = Field(default=1, ge=0, le=3)
    wait_business_days: int = Field(default=4, ge=1, le=30)
    cancel_on_reply: bool = True
    subject_prefix: str = "Re: "
    template: str = Field(min_length=10)


class BounceCircuitBreakerSettings(BaseModel):
    enabled: bool = True
    max_bounce_rate: float = Field(gt=0.0, le=1.0)
    min_sample_size: int = Field(ge=1)
    bounce_sender_patterns: list[str] = Field(default_factory=list)


class SpamGuardSettings(BaseModel):
    plain_text_only: bool = True
    max_words: int = Field(ge=20, le=300)
    require_personalized_hook: bool = True
    forbidden_words: list[str] = Field(default_factory=list)


class OutreachConfig(BaseModel):
    sending: SendingSettings
    active_window: ActiveWindowSettings
    followup: FollowupSettings
    bounce_circuit_breaker: BounceCircuitBreakerSettings
    spam_guard: SpamGuardSettings
    initial_template: str = Field(min_length=10)


class MatchingWeights(BaseModel):
    skill_overlap: float = Field(ge=0.0, le=1.0)
    experience_alignment: float = Field(ge=0.0, le=1.0)
    location_match: float = Field(ge=0.0, le=1.0)
    project_relevance: float = Field(ge=0.0, le=1.0)

    @model_validator(mode="after")
    def validate_sum(self) -> "MatchingWeights":
        total = (
            self.skill_overlap
            + self.experience_alignment
            + self.location_match
            + self.project_relevance
        )
        if abs(total - 1.0) > 0.01:
            raise ValueError(f"Matching weights must sum to 1.0, got {total:.3f}")
        return self


class MatchingRules(BaseModel):
    min_fit_score: float = Field(ge=0.0, le=100.0)
    max_yoe_allowed: float = Field(ge=0.0)
    yoe_tolerance_years: float = Field(default=1.0, ge=0.0)
    weights: MatchingWeights


class CompanyRules(BaseModel):
    company_cooldown_days: int = Field(ge=0)
    max_hr_contacts_per_company: int = Field(ge=1)
    company_blacklist: list[str] = Field(default_factory=list)


class ApplicationRules(BaseModel):
    review_before_submit: bool = True
    human_delay_min_ms: int = Field(ge=0)
    human_delay_max_ms: int = Field(ge=0)
    max_applications_per_run: int = Field(ge=1)
    save_screenshots: bool = True

    @model_validator(mode="after")
    def validate_delays(self) -> "ApplicationRules":
        if self.human_delay_min_ms > self.human_delay_max_ms:
            raise ValueError("human_delay_min_ms must be <= human_delay_max_ms")
        return self


class HRDiscoveryRules(BaseModel):
    enabled: bool = True
    min_fit_score_for_hr: float = Field(ge=0.0, le=100.0)
    max_contacts_discovered_per_company: int = Field(ge=1)
    linkedin_daily_profile_view_cap: int = Field(ge=0)
    enable_web_search: bool = True
    enable_career_page_scrape: bool = True
    enable_linkedin_search: bool = False
    enable_pattern_inference: bool = True
    require_smtp_or_api_verification: bool = False
    ignore_role_prefixes: list[str] = Field(default_factory=list)


class HumanInterventionRules(BaseModel):
    login_url_patterns: list[str] = Field(default_factory=list)
    login_text_patterns: list[str] = Field(default_factory=list)
    otp_text_patterns: list[str] = Field(default_factory=list)
    captcha_text_patterns: list[str] = Field(default_factory=list)
    captcha_selector_patterns: list[str] = Field(default_factory=list)


class RulesConfig(BaseModel):
    matching: MatchingRules
    companies: CompanyRules
    application: ApplicationRules
    hr_discovery: HRDiscoveryRules
    human_intervention: HumanInterventionRules


class BlacklistConfig(BaseModel):
    blacklisted_domains: list[str] = Field(default_factory=list)
    blacklisted_names: list[str] = Field(default_factory=list)
    notes: dict[str, str] = Field(default_factory=dict)


class AppConfig(BaseModel):
    base_dir: Path
    config_dir: Path
    env: EnvSettings
    profile: ProfileConfig
    resumes: ResumesConfig
    sources: SourcesConfig
    outreach: OutreachConfig
    rules: RulesConfig
    blacklist: BlacklistConfig

    def resolve_path(self, raw_path: str | Path) -> Path:
        p = Path(raw_path)
        if p.is_absolute():
            return p
        return (self.base_dir / p).resolve()

    @property
    def data_dir(self) -> Path:
        return self.resolve_path(self.env.job_engine_data_dir)

    @property
    def screenshots_dir(self) -> Path:
        return self.resolve_path(self.env.job_engine_artifacts_dir) / "screenshots"

    @property
    def reports_dir(self) -> Path:
        return self.resolve_path(self.env.job_engine_reports_dir)

    @property
    def database_url(self) -> str:
        url = self.env.database_url
        prefix = "sqlite+aiosqlite:///"
        if url.startswith(prefix):
            raw_db = url[len(prefix) :]
            if raw_db != ":memory:" and not Path(raw_db).is_absolute():
                abs_db = self.resolve_path(raw_db)
                return f"{prefix}{abs_db.as_posix()}"
        return url

    def all_blacklisted_tokens(self) -> tuple[set[str], set[str]]:
        """Return normalized `(domains, names)` merged from blacklist.yaml & rules.yaml."""
        domains: set[str] = {
            d.strip().lower().removeprefix("www.")
            for d in self.blacklist.blacklisted_domains
            if d.strip()
        }
        names: set[str] = {
            n.strip().lower() for n in self.blacklist.blacklisted_names if n.strip()
        }
        for entry in self.rules.companies.company_blacklist:
            token = entry.strip().lower()
            if not token:
                continue
            if "." in token and " " not in token:
                domains.add(token.removeprefix("www."))
            else:
                names.add(token)
        return domains, names

    def is_company_blacklisted(self, company_name: str, company_domain: str) -> bool:
        domains, names = self.all_blacklisted_tokens()
        norm_domain = (company_domain or "").strip().lower().removeprefix("www.")
        norm_name = (company_name or "").strip().lower()
        if norm_domain and norm_domain in domains:
            return True
        if norm_name and norm_name in names:
            return True
        for blocked_domain in domains:
            if norm_domain and norm_domain.endswith("." + blocked_domain):
                return True
        return False


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"Required config file not found: {path}")
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Config file {path} must contain a YAML mapping at root.")
    return data


def load_config(
    config_dir: Path | None = None,
    env_file: Path | None = None,
    base_dir: Path | None = None,
) -> AppConfig:
    """Load and validate `.env` and all `/config/*.yaml` files."""
    resolved_base = (base_dir or Path.cwd()).resolve()
    resolved_env_file = env_file if env_file is not None else (resolved_base / ".env")
    env = EnvSettings.from_env(resolved_env_file if resolved_env_file.exists() else None)

    resolved_cfg_dir = (
        config_dir
        if config_dir is not None
        else (
            env.job_engine_config_dir
            if env.job_engine_config_dir.is_absolute()
            else (resolved_base / env.job_engine_config_dir).resolve()
        )
    )

    profile = ProfileConfig.model_validate(_read_yaml(resolved_cfg_dir / "profile.yaml"))
    resumes = ResumesConfig.model_validate(_read_yaml(resolved_cfg_dir / "resumes.yaml"))
    sources = SourcesConfig.model_validate(_read_yaml(resolved_cfg_dir / "sources.yaml"))
    outreach = OutreachConfig.model_validate(_read_yaml(resolved_cfg_dir / "outreach.yaml"))
    rules = RulesConfig.model_validate(_read_yaml(resolved_cfg_dir / "rules.yaml"))
    blacklist_path = resolved_cfg_dir / "blacklist.yaml"
    blacklist = (
        BlacklistConfig.model_validate(_read_yaml(blacklist_path))
        if blacklist_path.exists()
        else BlacklistConfig()
    )

    return AppConfig(
        base_dir=resolved_base,
        config_dir=resolved_cfg_dir,
        env=env,
        profile=profile,
        resumes=resumes,
        sources=sources,
        outreach=outreach,
        rules=rules,
        blacklist=blacklist,
    )
