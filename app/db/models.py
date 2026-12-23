"""Database schema for the master backlink-opportunity database."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


# --- status values -------------------------------------------------------
STATUS_NEW = "new"           # discovered, never checked
STATUS_LIVE = "live"         # responded 2xx
STATUS_REDIRECT = "redirect"  # resolved elsewhere, final_url stored
STATUS_DEAD = "dead"         # 4xx/5xx/DNS failure past retry budget
STATUS_BLOCKED = "blocked"   # 403/429/robots-disallowed -> keep, don't hammer

# --- opportunity kinds ---------------------------------------------------
KIND_PROFILE = "profile"
KIND_DIRECTORY = "directory"
KIND_WEB2 = "web2"
KIND_BOOKMARK = "bookmark"
KIND_ARTICLE = "article"
KIND_FORUM = "forum"
KIND_QA = "qa"
KIND_UNKNOWN = "unknown"


class Opportunity(Base):
    """One discovered backlink opportunity URL."""

    __tablename__ = "opportunities"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    url: Mapped[str] = mapped_column(String(2048), unique=True, index=True)
    domain: Mapped[str] = mapped_column(String(255), index=True)
    root_domain: Mapped[str] = mapped_column(String(255), index=True)

    kind: Mapped[str] = mapped_column(String(32), default=KIND_UNKNOWN, index=True)
    submission_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)

    source: Mapped[str] = mapped_column(String(64), index=True)       # github | footprint | import
    source_detail: Mapped[str | None] = mapped_column(String(512), nullable=True)

    status: Mapped[str] = mapped_column(String(16), default=STATUS_NEW, index=True)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    final_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    title: Mapped[str | None] = mapped_column(String(512), nullable=True)

    signals: Mapped[dict] = mapped_column(JSON, default=dict)
    score: Mapped[float] = mapped_column(Float, default=0.0, index=True)

    # denormalised from domain_metrics so every export and filter stays a
    # single-table query; refreshed by the metrics job
    page_rank: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    metrics_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    fail_count: Mapped[int] = mapped_column(Integer, default=0)
    check_count: Mapped[int] = mapped_column(Integer, default=0)

    used: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    last_checked: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    classified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_opportunities_status_kind", "status", "kind"),
        Index("ix_opportunities_root_kind", "root_domain", "kind"),
    )


class SeedSource(Base):
    """A public list (GitHub repo file, gist, raw URL) we harvest URLs from."""

    __tablename__ = "seed_sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    url: Mapped[str] = mapped_column(String(1024), unique=True)
    kind_hint: Mapped[str | None] = mapped_column(String(32), nullable=True)
    label: Mapped[str | None] = mapped_column(String(255), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    last_fetched: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    urls_found: Mapped[int] = mapped_column(Integer, default=0)
    urls_new: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class Footprint(Base):
    """A search query template used to discover new opportunities."""

    __tablename__ = "footprints"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    query: Mapped[str] = mapped_column(String(512))
    kind_hint: Mapped[str] = mapped_column(String(32), default=KIND_UNKNOWN)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    last_run: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    run_count: Mapped[int] = mapped_column(Integer, default=0)
    results_total: Mapped[int] = mapped_column(Integer, default=0)
    results_new: Mapped[int] = mapped_column(Integer, default=0)

    __table_args__ = (UniqueConstraint("query", name="uq_footprint_query"),)


class JobRun(Base):
    """Health/audit trail for every scheduled job execution."""

    __tablename__ = "job_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job: Mapped[str] = mapped_column(String(64), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    processed: Mapped[int] = mapped_column(Integer, default=0)
    created: Mapped[int] = mapped_column(Integer, default=0)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)


# =========================================================================
# Module: domain quality metrics
# =========================================================================

class DomainMetrics(Base):
    """Authority metrics for one root domain, cached and refreshed on a cycle."""

    __tablename__ = "domain_metrics"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    root_domain: Mapped[str] = mapped_column(String(255), unique=True, index=True)

    # 0-10 logarithmic authority (Open PageRank) - the free signal
    page_rank: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    # global position, lower is stronger
    global_rank: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # optional paid enrichment
    domain_rating: Mapped[float | None] = mapped_column(Float, nullable=True)
    backlinks: Mapped[int | None] = mapped_column(Integer, nullable=True)
    referring_domains: Mapped[int | None] = mapped_column(Integer, nullable=True)
    organic_traffic: Mapped[int | None] = mapped_column(Integer, nullable=True)
    spam_score: Mapped[float | None] = mapped_column(Float, nullable=True)

    provider: Mapped[str] = mapped_column(String(32), default="openpagerank")
    raw: Mapped[dict] = mapped_column(JSON, default=dict)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    error: Mapped[str | None] = mapped_column(String(255), nullable=True)


# =========================================================================
# Module: backlink tracker (links YOU placed)
# =========================================================================

LINK_PENDING = "pending"          # submitted, not seen live yet
LINK_LIVE = "live"                # link found on the page
LINK_MISSING = "missing"          # page loads, link is gone
LINK_UNREACHABLE = "unreachable"  # page itself failed to load


class Backlink(Base):
    """A link you placed: where it lives, where it points, is it still there."""

    __tablename__ = "backlinks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    source_url: Mapped[str] = mapped_column(String(2048), index=True)   # page holding the link
    source_domain: Mapped[str] = mapped_column(String(255), index=True)
    target_url: Mapped[str] = mapped_column(String(2048), index=True)   # your page
    target_domain: Mapped[str] = mapped_column(String(255), index=True)

    anchor_expected: Mapped[str | None] = mapped_column(String(255), nullable=True)
    anchor_found: Mapped[str | None] = mapped_column(String(255), nullable=True)
    project: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)

    status: Mapped[str] = mapped_column(String(16), default=LINK_PENDING, index=True)
    is_dofollow: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    rel: Mapped[str | None] = mapped_column(String(128), nullable=True)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)

    first_seen_live: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lost_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_checked: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    check_count: Mapped[int] = mapped_column(Integer, default=0)

    opportunity_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        UniqueConstraint("source_url", "target_url", name="uq_backlink_pair"),
        Index("ix_backlinks_project_status", "project", "status"),
    )


# =========================================================================
# Module: outreach
# =========================================================================

PROSPECT_NEW = "new"
PROSPECT_READY = "ready"          # contact found, message drafted
PROSPECT_QUEUED = "queued"        # approved, waiting to send
PROSPECT_CONTACTED = "contacted"
PROSPECT_REPLIED = "replied"
PROSPECT_WON = "won"              # link placed
PROSPECT_LOST = "lost"
PROSPECT_NO_CONTACT = "no_contact"
PROSPECT_OPTED_OUT = "opted_out"


class Prospect(Base):
    """A site worth a personal email rather than a form submission."""

    __tablename__ = "prospects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    root_domain: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    url: Mapped[str] = mapped_column(String(2048))

    kind: Mapped[str] = mapped_column(String(32), default=KIND_UNKNOWN)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    emails_all: Mapped[list] = mapped_column(JSON, default=list)
    contact_page: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    contact_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    site_title: Mapped[str | None] = mapped_column(String(255), nullable=True)

    project: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    template: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default=PROSPECT_NEW, index=True)

    page_rank: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    score: Mapped[float] = mapped_column(Float, default=0.0, index=True)

    contacted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_touch_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    follow_ups: Mapped[int] = mapped_column(Integer, default=0)
    replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    opportunity_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class OutreachMessage(Base):
    """Every drafted/sent email - the audit trail and the follow-up chain."""

    __tablename__ = "outreach_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    prospect_id: Mapped[int] = mapped_column(Integer, index=True)
    sequence: Mapped[int] = mapped_column(Integer, default=0)  # 0 = first mail

    to_email: Mapped[str] = mapped_column(String(255))
    subject: Mapped[str] = mapped_column(String(512))
    body: Mapped[str] = mapped_column(Text)
    template: Mapped[str | None] = mapped_column(String(64), nullable=True)

    approved: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    sent: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Suppression(Base):
    """Never contact these again: opt-outs, bounces, manual blocks."""

    __tablename__ = "suppressions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    value: Mapped[str] = mapped_column(String(255), unique=True, index=True)  # email or domain
    reason: Mapped[str] = mapped_column(String(128), default="manual")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# =========================================================================
# Module: submission engine (the sites YOU own, and attempts to list them)
# =========================================================================


class TargetSite(Base):
    """One of your own sites: the data every submission form asks for.

    You fill this in once. The submitter maps these fields onto whatever the
    remote form happens to call them.
    """

    __tablename__ = "target_sites"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    url: Mapped[str] = mapped_column(String(2048), unique=True)
    domain: Mapped[str] = mapped_column(String(255), index=True)

    title: Mapped[str] = mapped_column(String(255))
    description_short: Mapped[str | None] = mapped_column(String(255), nullable=True)
    description_long: Mapped[str | None] = mapped_column(Text, nullable=True)
    keywords: Mapped[str | None] = mapped_column(String(512), nullable=True)
    category: Mapped[str | None] = mapped_column(String(128), nullable=True)

    owner_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    company: Mapped[str | None] = mapped_column(String(128), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    city: Mapped[str | None] = mapped_column(String(128), nullable=True)
    country: Mapped[str | None] = mapped_column(String(64), nullable=True)

    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    password: Mapped[str | None] = mapped_column(String(128), nullable=True)

    enabled: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    # Directory submission is opt-out per site. Variants of one product (typo
    # domains, regional copies) should list ONE of them: a directory that
    # receives thirty near-identical listings deletes all thirty. Instant
    # backlinks ignore this flag.
    directories: Mapped[bool] = mapped_column(Boolean, default=True)
    daily_limit: Mapped[int] = mapped_column(Integer, default=30)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# --- submission outcomes -------------------------------------------------
SUB_PENDING = "pending"            # queued, not attempted
SUB_SUBMITTED = "submitted"        # form accepted, awaiting moderation/verification
SUB_LIVE = "live"                  # link confirmed on the target site
SUB_FAILED = "failed"              # form rejected it, or the attempt errored
SUB_SKIPPED_CAPTCHA = "skipped_captcha"
SUB_SKIPPED_EMAIL = "skipped_email"
SUB_SKIPPED_LOGIN = "skipped_login"
SUB_SKIPPED_PAID = "skipped_paid"
SUB_NO_FORM = "no_form"            # nothing submittable found on the page


class Submission(Base):
    """One attempt to place a link on one opportunity, with the full trace.

    Every attempt is recorded even when it is skipped, because the skip reason
    is the most useful output this module produces: it tells you exactly which
    part of the database is reachable without captcha solving or a mailbox.
    """

    __tablename__ = "submissions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    opportunity_id: Mapped[int] = mapped_column(Integer, index=True)
    target_site_id: Mapped[int] = mapped_column(Integer, index=True)

    submit_url: Mapped[str] = mapped_column(String(2048))
    method: Mapped[str | None] = mapped_column(String(8), nullable=True)
    engine: Mapped[str] = mapped_column(String(16), default="http")  # http | browser

    status: Mapped[str] = mapped_column(String(24), default=SUB_PENDING, index=True)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    result_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)

    fields_sent: Mapped[dict] = mapped_column(JSON, default=dict)
    blockers: Mapped[list] = mapped_column(JSON, default=list)   # captcha, email, login...

    backlink_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        UniqueConstraint("opportunity_id", "target_site_id", name="uq_submission_pair"),
        Index("ix_submissions_status_site", "status", "target_site_id"),
    )


# =========================================================================
# Module: instant backlinks (public "site report" pages)
# =========================================================================
# Many public tools (site-info, whois, SEO-report, worth calculators) build a
# page for any domain the moment it is requested, and that page links to the
# domain. A template is one such URL pattern with a {{DOMAIN}}-style
# placeholder. Nothing is posted: one GET per site, then the page is read to
# see whether the link is really there.

TPL_UNTESTED = "untested"
TPL_WORKS = "works"        # produced a verified link at least once
TPL_NOLINK = "nolink"      # page loads but never links to the site
TPL_DEAD = "dead"          # errors / 4xx-5xx / redirects to the site itself

IA_LINKED = "linked"       # page holds a link to the site: a real backlink
IA_NOLINK = "nolink"
IA_REDIRECT = "redirect"   # template only redirected to the site (not a link)
IA_ERROR = "error"
IA_ROBOTS = "robots"       # robots.txt disallows it


class LinkTemplate(Base):
    __tablename__ = "link_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    template: Mapped[str] = mapped_column(String(1024), unique=True)
    host: Mapped[str] = mapped_column(String(255), index=True)
    source: Mapped[str | None] = mapped_column(String(512), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default=TPL_UNTESTED, index=True)
    tries: Mapped[int] = mapped_column(Integer, default=0)
    links: Mapped[int] = mapped_column(Integer, default=0)
    dofollow_links: Mapped[int] = mapped_column(Integer, default=0)
    # the page draws its link with JavaScript: only the browser lane can see it
    needs_browser: Mapped[bool] = mapped_column(Boolean, default=False)
    last_tried: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class InstantAttempt(Base):
    __tablename__ = "instant_attempts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    template_id: Mapped[int] = mapped_column(Integer, index=True)
    target_site_id: Mapped[int] = mapped_column(Integer, index=True)
    page_url: Mapped[str] = mapped_column(String(2048))
    final_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    status: Mapped[str] = mapped_column(String(16), index=True)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    link_href: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    is_dofollow: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    backlink_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    attempted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        UniqueConstraint("template_id", "target_site_id", name="uq_instant_pair"),
    )
