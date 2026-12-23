"""Central configuration, loaded from environment / .env."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ROOT / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    database_url: str = "sqlite:///./data/blf.db"

    # Search. The project targets Bing discovery, so SearXNG defaults to Bing.
    search_provider: str = "searxng"
    searxng_url: str = "http://searxng:8080"
    searxng_engines: str = "bing"
    searxng_language: str = "en"
    searxng_safesearch: int = 0
    serper_api_key: str = ""
    brave_api_key: str = ""

    github_token: str = ""

    # `blf site discover-local`: your site builds, <dir>/<batch>/<domain>/index.html,
    # and ';'-separated globs of .xlsx/.csv/.txt files that list your domains
    local_sites_dir: str = ""
    local_site_lists: str = ""
    # directory forms for sites found by `site discover-local`: "first" = a new
    # product's first site only, "all" = every new site
    discover_directories: str = "first"

    metrics_provider: str = "openpagerank"
    openpagerank_api_key: str = ""
    dataforseo_login: str = ""
    dataforseo_password: str = ""
    metrics_refresh_days: int = 90
    metrics_batch_domains: int = 500
    min_page_rank: float = 0.0

    job_tracker_hours: int = 12
    tracker_batch_size: int = 200
    tracker_recheck_days: int = 7

    # submission engine
    # Dry run by default: the queue is worked and every form is parsed and
    # filled, but nothing is ever POSTed until you turn this off deliberately.
    job_submit_hours: int = 6
    submitter_dry_run: bool = True
    submitter_batch_size: int = 25
    submitter_scan_size: int = 300     # pages looked at per site to find usable forms
    # forms sent to ONE directory per 24h across all your sites: many sites
    # arriving at once at the same directory looks like (and is treated as) spam
    submitter_per_directory_daily: int = 10
    # a text file of domains (one per line) whose sites get directory forms first;
    # every other site follows, the ones with the fewest submissions first
    submit_priority_domains: str = ""
    # regex of niches your sites do not belong in (empty = built-in default)
    submitter_offtopic: str = ""
    # only list on pages that call themselves a general directory / add-url page
    submitter_require_general: bool = True
    # an accepted submission not found in the directory after this many days
    # is reported as not approved
    submission_approval_days: int = 45
    submitter_user_agent: str = ""
    # blockers to attempt anyway, comma separated: captcha,email_verification,
    # login_required,paid. Empty = skip every blocked site (the safe default).
    submitter_allow_blockers: str = ""

    # instant backlinks (public site-report pages, GET only)
    job_instant_hours: int = 12
    instant_batch_size: int = 600      # templates per site per run
    instant_timeout: int = 12          # seconds per read; connect capped at 8
    # browser lane: report pages that draw their link with JavaScript
    browser_executable: str = ""       # a Chromium build; empty = Playwright's own
    browser_workers: int = 6           # pages rendered at once
    browser_page_seconds: int = 30     # per page, load + scripts

    # outreach
    outreach_enabled: bool = False           # master switch for actually sending
    outreach_require_approval: bool = True   # drafts wait for approval by default
    outreach_daily_limit: int = 25
    outreach_follow_up_days: int = 5
    outreach_max_follow_ups: int = 2
    outreach_from_name: str = ""
    outreach_from_email: str = ""
    outreach_reply_to: str = ""
    outreach_min_page_rank: float = 0.0
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_starttls: bool = True

    user_agent: str = "BingLinkFinder/1.0"
    request_timeout: int = 20
    checker_concurrency: int = 16
    checker_batch_size: int = 500
    per_domain_delay: float = 2.0
    respect_robots_txt: bool = True

    job_github_seeds_hours: int = 24
    job_footprint_hours: int = 6
    job_classify_minutes: int = 30
    job_checker_hours: int = 1
    job_recheck_days: int = 14
    job_report_hour: int = 9

    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    api_host: str = "0.0.0.0"
    api_port: int = 8000
    dashboard_key: str = ""

    @property
    def export_dir(self) -> Path:
        d = ROOT / "exports"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def config_dir(self) -> Path:
        return ROOT / "config"


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    if s.database_url.startswith("sqlite"):
        (ROOT / "data").mkdir(parents=True, exist_ok=True)
    return s


settings = get_settings()
