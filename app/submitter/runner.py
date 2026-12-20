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
from datetime import timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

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
from app.trackers.backlink_tracker import add_backlink

log = logging.getLogger(__name__)

SUBMITTABLE_KINDS = (
    KIND_DIRECTORY, KIND_PROFILE, KIND_WEB2, KIND_BOOKMARK, KIND_FORUM,
    KIND_QA, KIND_ARTICLE,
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

    stmt = (
        select(Opportunity)
        .where(
            Opportunity.status.in_([STATUS_LIVE, STATUS_REDIRECT]),
            Opportunity.kind.in_(SUBMITTABLE_KINDS),
            Opportunity.id.notin_(done),
        )
        .order_by(Opportunity.score.desc(), Opportunity.page_rank.desc().nullslast())
        .limit(limit)
    )
    return list(session.execute(stmt).scalars())


def submitted_today(session: Session, site_id: int) -> int:
    since = utcnow() - timedelta(days=1)
    return (
        session.scalar(
            select(func.count(Submission.id)).where(
                Submission.target_site_id == site_id,
                Submission.attempted_at >= since,
                Submission.status.in_([SUB_SUBMITTED, SUB_FAILED]),
            )
        )
        or 0
    )


def run(
    session: Session,
    limit: int | None = None,
    dry_run: bool | None = None,
    site_id: int | None = None,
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
            budget = min(limit, max(0, site.daily_limit - submitted_today(session, site.id)))
            if budget <= 0:
                log.info("site %s has spent its daily limit", site.domain)
                continue

            data = SiteData.from_model(site)
            for opp in queue_for_site(session, site, budget):
                target = opp.submission_url or opp.final_url or opp.url
                result = engine.submit_one(
                    client, target, data, dry_run=dry_run, allow_blockers=allow
                )

                # a dry run that was never posted keeps the row "pending";
                # a blocker or a missing form is final in either mode
                if result.status == engine.SUB_PENDING_DRY:
                    status = SUB_PENDING
                else:
                    status = result.status

                # reuse the dry-run row for this pair (the pair is unique)
                record = session.execute(
                    select(Submission).where(
                        Submission.opportunity_id == opp.id,
                        Submission.target_site_id == site.id,
                    )
                ).scalar_one_or_none()
                if record is None:
                    record = Submission(opportunity_id=opp.id, target_site_id=site.id)
                    session.add(record)

                posted = not dry_run and status != SUB_PENDING
                record.submit_url = target
                record.method = result.method
                record.engine = "http"
                record.status = status
                record.http_status = result.http_status
                record.result_url = result.result_url
                record.detail = result.detail[:4000] if result.detail else None
                record.fields_sent = result.fields_sent or {}
                record.blockers = result.blockers or []
                record.attempts = (record.attempts or 0) + (1 if posted else 0)
                record.attempted_at = utcnow()
                session.flush()

                key = "dry_run" if dry_run else record.status
                summary[key] = summary.get(key, 0) + 1
                summary["attempted"] += 1

                # a real submission becomes a tracked link straight away
                if not dry_run and record.status == SUB_SUBMITTED:
                    link = add_backlink(
                        session,
                        record.result_url or target,
                        site.url,
                        anchor=site.title,
                        project=f"submission:{site.domain}",
                        notes=f"auto-submitted via {target}",
                    )
                    if link:
                        record.backlink_id = link.id

                log.info(
                    "%s %s -> %s (%s)",
                    "DRY RUN" if dry_run else "SUBMIT",
                    target[:70],
                    record.status,
                    (result.detail or "")[:80],
                )
                session.flush()

    return summary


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
