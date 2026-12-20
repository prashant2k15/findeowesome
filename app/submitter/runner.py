"""Queue and run submissions: which opportunity, for which of your sites.

Selection rules, in order:
  * only opportunities verified live, of a submittable kind
  * highest scoring first (the ones that actually looked like a submit page)
  * never the same (opportunity, site) pair twice - a directory that receives
    the same listing repeatedly deletes all of them
  * per-site daily cap, and a global batch cap

Anything that succeeds is registered with the backlink tracker immediately, so
the existing verifier answers the only question that matters: did the link
actually appear?
"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import urlsplit

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.checkers.live_checker import DomainThrottle
from app.config import settings
from app.db.models import (
    KIND_ARTICLE,
    KIND_BOOKMARK,
    KIND_DIRECTORY,
    KIND_FORUM,
    KIND_PROFILE,
    KIND_QA,
    KIND_WEB2,
    STATUS_LIVE,
    STATUS_REDIRECT,
    SUB_FAILED,
    SUB_PENDING,
    SUB_SUBMITTED,
    Opportunity,
    Submission,
    TargetSite,
    utcnow,
)
from app.submitter import engine
from app.submitter.field_map import SiteData
from app.processors.url_cleaner import host_of, root_domain
from app.trackers.backlink_tracker import add_backlink

log = logging.getLogger(__name__)

SUBMITTABLE_KINDS = (
    KIND_DIRECTORY, KIND_PROFILE, KIND_WEB2, KIND_BOOKMARK, KIND_FORUM,
    KIND_QA, KIND_ARTICLE,
)

SITE_INDEPENDENT_SKIPS = (
    "skipped_captcha", "skipped_email", "skipped_login", "skipped_paid", "no_form",
)

# Statuses that mean "we already dealt with this pair, do not retry"
TERMINAL = (
    SUB_SUBMITTED, "live", "skipped_captcha", "skipped_email",
    "skipped_login", "skipped_paid", "no_form",
)


def queue_for_site(session: Session, site: TargetSite, limit: int) -> list[Opportunity]:
    """Opportunities this site has not been submitted to yet.

    A dry-run row (status ``pending``) does not count as done: it only shows
    what would be sent, so a later live run must still be able to work it.
    """
    done = select(Submission.opportunity_id).where(
        Submission.target_site_id == site.id,
        Submission.status != SUB_PENDING,
    )

    # a captcha / JS-only form / paywall is the same for every one of your
    # sites, so a page another site already hit one on is not fetched again
    blocked_anywhere = select(Submission.opportunity_id).where(
        or_(
            Submission.status.in_(SITE_INDEPENDENT_SKIPS),
            # failed before anything was sent (no URL field, a required
            # field we cannot fill, page gone): the same for every site
            (Submission.status == SUB_FAILED) & (Submission.attempts == 0),
        )
    )
    previewed = select(Submission.opportunity_id).where(
        Submission.target_site_id == site.id,
        Submission.status == SUB_PENDING,
    )
    stmt = (
        select(Opportunity)
        .where(
            Opportunity.status.in_([STATUS_LIVE, STATUS_REDIRECT]),
            Opportunity.kind.in_(SUBMITTABLE_KINDS),
            Opportunity.id.notin_(done),
            Opportunity.id.notin_(blocked_anywhere),
        )
        # forms a dry run already proved usable go first, then by score
        .order_by(
            Opportunity.id.in_(previewed).desc(),
            Opportunity.score.desc(),
            Opportunity.page_rank.desc().nullslast(),
        )
        .limit(limit)
    )
    return list(session.execute(stmt).scalars())


def submitted_today(session: Session, site_id: int) -> int:
    """Forms actually sent for this site in the last 24h (skips are free)."""
    since = utcnow() - timedelta(days=1)
    return (
        session.scalar(
            select(func.count(Submission.id)).where(
                Submission.target_site_id == site_id,
                Submission.attempted_at >= since,
                Submission.attempts > 0,
            )
        )
        or 0
    )


def run(
    session: Session,
    limit: int | None = None,
    dry_run: bool | None = None,
    site_id: int | None = None,
    scan: int | None = None,
) -> dict:
    """Work the submission queue for every enabled target site."""
    limit = limit or settings.submitter_batch_size
    dry_run = settings.submitter_dry_run if dry_run is None else dry_run

    stmt = select(TargetSite).where(TargetSite.enabled.is_(True))
    if site_id:
        stmt = stmt.where(TargetSite.id == site_id)
    sites = list(session.execute(stmt).scalars())

    summary: dict[str, int] = {"attempted": 0}
    if not sites:
        log.warning("no target sites configured - add one with `blf site add`")
        return summary

    allow = tuple(
        b.strip() for b in (settings.submitter_allow_blockers or "").split(",") if b.strip()
    )

    with engine.make_client() as client:
        for site in sites:
            # the daily limit is about forms SENT; a dry run sends nothing
            if dry_run:
                budget = limit
            else:
                budget = min(limit, max(0, site.daily_limit - submitted_today(session, site.id)))
            if budget <= 0:
                log.info("site %s has spent its daily limit", site.domain)
                continue

            data = SiteData.from_model(site)
            queue = queue_for_site(session, site, max(budget, scan or settings.submitter_scan_size))

            # Pass 1 - read every page at once (GET only, never posts). Most
            # pages die here on a captcha or a JavaScript form, so this is
            # where the time goes; one in-flight request per host.
            previews = _preview_all(client, queue, data, allow)

            # Pass 2 - in score order: record skips, send usable forms one at a
            # time (a fresh GET right before each POST keeps CSRF tokens valid),
            # and stop once `budget` forms have really been sent.
            sent = 0
            # one listing per directory per site, however many of its pages
            # (category URLs, duplicates in the lists) are in the queue
            posted_hosts = _posted_hosts(session, site.id)
            for opp, target, preview in previews:
                host = root_domain(host_of(target))
                if not dry_run and preview.status == engine.SUB_PENDING_DRY and host in posted_hosts:
                    continue
                if dry_run and summary.get("dry_run", 0) >= budget:
                    break
                if not dry_run and sent >= budget:
                    break
                if preview.status == engine.SUB_PENDING_DRY and not dry_run:
                    result = engine.submit_one(client, target, data, dry_run=False, allow_blockers=allow)
                else:
                    result = preview

                status = SUB_PENDING if result.status == engine.SUB_PENDING_DRY else result.status
                record = _record(session, opp, site, target, result, status)
                sent += int(result.posted)
                if result.posted:
                    posted_hosts.add(host)

                key = "dry_run" if status == SUB_PENDING else status
                summary[key] = summary.get(key, 0) + 1
                summary["attempted"] += 1

                # a real submission becomes a tracked link straight away
                if result.posted and status == SUB_SUBMITTED:
                    link = add_backlink(
                        session,
                        record.result_url or target,
                        site.url,
                        anchor=site.title,
                        project=f"submission:{site.domain}"[:64],
                        notes=f"auto-submitted via {target}",
                    )
                    if link:
                        record.backlink_id = link.id

                if result.posted or status == SUB_PENDING:
                    log.info("%s %s -> %s (%s)", "DRY RUN" if dry_run else "SUBMIT",
                             target[:70], status, (result.detail or "")[:80])
                session.flush()
            session.commit()

    return summary


def _posted_hosts(session: Session, site_id: int) -> set[str]:
    """Directories this site has already sent a form to."""
    urls = session.execute(
        select(Submission.submit_url).where(
            Submission.target_site_id == site_id, Submission.attempts > 0
        )
    ).scalars()
    return {root_domain(host_of(u)) for u in urls if u}


def _preview_all(client, queue, data: SiteData, allow) -> list:
    """Dry-run every queued page concurrently; keep the queue's order."""
    throttle = DomainThrottle(settings.per_domain_delay)

    def one(opp):
        target = opp.submission_url or opp.final_url or opp.url
        host = (urlsplit(target).hostname or "").lower()
        lock = throttle.acquire(host)
        try:
            return engine.submit_one(client, target, data, dry_run=True, allow_blockers=allow)
        finally:
            throttle.release(host, lock)

    with ThreadPoolExecutor(max_workers=settings.checker_concurrency) as pool:
        results = list(pool.map(one, queue))
    return [
        (opp, opp.submission_url or opp.final_url or opp.url, res)
        for opp, res in zip(queue, results)
    ]


def _record(session: Session, opp, site, target: str, result, status: str) -> Submission:
    """Write one attempt; the dry-run row for the same pair is reused."""
    record = session.execute(
        select(Submission).where(
            Submission.opportunity_id == opp.id,
            Submission.target_site_id == site.id,
        )
    ).scalar_one_or_none()
    if record is None:
        record = Submission(opportunity_id=opp.id, target_site_id=site.id)
        session.add(record)
    record.submit_url = target
    record.method = result.method
    record.engine = "http"
    record.status = status
    record.http_status = result.http_status
    record.result_url = result.result_url
    record.detail = result.detail[:4000] if result.detail else None
    record.fields_sent = result.fields_sent or {}
    record.blockers = result.blockers or []
    record.attempts = (record.attempts or 0) + (1 if result.posted else 0)
    record.attempted_at = utcnow()
    session.flush()
    return record


def reachability_report(session: Session) -> dict:
    """How much of the database is actually reachable under current policy?

    This is the number to look at before expecting results: it says how many
    opportunities died on a captcha or an email requirement rather than on a
    bug.
    """
    rows = session.execute(
        select(Submission.status, func.count(Submission.id)).group_by(Submission.status)
    ).all()
    counts = {status: count for status, count in rows}
    total = sum(counts.values())
    reachable = counts.get(SUB_SUBMITTED, 0) + counts.get("live", 0)
    return {
        "total_attempts": total,
        "reachable": reachable,
        "reachable_pct": round(100 * reachable / total, 1) if total else 0.0,
        "by_status": counts,
    }
