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
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import urlsplit

from sqlalchemy import and_, case, func, not_, or_, select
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
from app.submitter.field_map import SiteData, classify_field
from app.processors.url_cleaner import host_of, root_domain
from app.trackers.backlink_tracker import add_backlink

log = logging.getLogger(__name__)

SUBMITTABLE_KINDS = (
    KIND_DIRECTORY, KIND_PROFILE, KIND_WEB2, KIND_BOOKMARK, KIND_FORUM,
    KIND_QA, KIND_ARTICLE,
)

SUB_POSTING = "posting"                    # claimed right before a POST
SUB_SKIPPED_DUPLICATE = "skipped_duplicate"  # site already listed at this directory

SITE_INDEPENDENT_SKIPS = (
    "skipped_captcha", "skipped_email", "skipped_login", "skipped_paid", "no_form",
)

# Statuses that mean "we already dealt with this pair, do not retry"
TERMINAL = (
    SUB_SUBMITTED, "live", "skipped_captcha", "skipped_email",
    "skipped_login", "skipped_paid", "no_form",
)


# sites whose sent forms a directory must reject (with none accepted) before
# it stops getting forms for your other sites
POST_FAIL_SITES = 2

# words in a missing-field name that a site record might be able to fill
SITE_DATA_HINTS = ("mail", "owner", "contact", "pass", "user", "login", "phone", "tel",
                   "mobile", "company", "business", "organi", "city", "town", "address",
                   "zip", "postal", "country", "keyword")

# The "day" behind every daily cap. Shorter than 24h on purpose: a cycle that
# runs once a day starts a little earlier or later each time, and with a full
# 24h window yesterday's forms would still count and today's run would send
# nothing. Two runs on the same day still share one cap.
CAP_WINDOW = timedelta(hours=20)

# a page that timed out, refused the connection or answered 5xx/429 for one of
# your sites is not fetched for the others for this long
SHARED_TRANSIENT_HOURS = 12

# SiteData fields read from a TargetSite column of the same name
_SITE_COLUMNS = ("email", "description_short", "description_long", "keywords", "category",
                 "owner_name", "company", "phone", "city", "country", "username", "password")
_MISSING_PREFIX = "required fields we cannot fill:"


def _filled_by_some_site(session: Session) -> set[str]:
    """SiteData keys at least one enabled site has a value for."""
    have = {"url", "title"}
    row = session.execute(
        select(*[func.max(func.length(func.coalesce(getattr(TargetSite, c), "")))
                 for c in _SITE_COLUMNS]).where(TargetSite.enabled.is_(True))
    ).one()
    have.update(c for c, n in zip(_SITE_COLUMNS, row) if n)
    if "description_short" in have:             # long falls back to short
        have.add("description_long")
    return have


def _nobody_fills(field: str, have: set[str]) -> bool:
    key = classify_field(field)
    if key is None:
        # a field we do not recognise by name: only shared when its name does
        # not hint at something a site record holds (the label might have)
        return not any(h in field.lower() for h in SITE_DATA_HINTS)
    return key not in have


def unfillable_everywhere(session: Session) -> list[int]:
    """Opportunities whose form has a required field none of your sites can fill.

    Every site sees the same form, so one required field that no site record
    has a value for (a password, a phone when no site has one, a tool_name)
    fails the form for all of them.
    """
    have = _filled_by_some_site(session)
    rows = session.execute(
        select(Submission.opportunity_id, Submission.detail, Submission.blockers).distinct().where(
            Submission.status == SUB_FAILED,
            Submission.attempts == 0,
            Submission.detail.like(_MISSING_PREFIX + "%"),
        )
    )
    out: set[int] = set()
    for opp_id, detail, blockers in rows:
        needs = [b[len(engine.UNFILLED):] for b in (blockers or [])
                 if isinstance(b, str) and b.startswith(engine.UNFILLED)]
        if needs:                    # recorded with the key each field maps to
            if any(k == "-" or k not in have for k in needs):
                out.add(opp_id)
        elif any(_nobody_fills(f.strip(), have)        # older rows: field names only
                 for f in detail[len(_MISSING_PREFIX):].split(",") if f.strip()):
            out.add(opp_id)
    return sorted(out)


def queue_for_site(session: Session, site: TargetSite, limit: int) -> list[Opportunity]:
    """Opportunities this site has not been submitted to yet.

    A dry-run row (status ``pending``) does not count as done: it only shows
    what would be sent, so a later live run must still be able to work it.
    """
    # A temporary failure before anything was sent (timeout, 5xx, 429) is
    # retried on the next day's run; everything else this site saw is final.
    retry_after = utcnow() - CAP_WINDOW
    transient = and_(
        Submission.status == SUB_FAILED,
        Submission.attempts == 0,
        or_(Submission.http_status.is_(None), Submission.http_status >= 500,
            Submission.http_status == 429),
        Submission.attempted_at < retry_after,
    )
    done = select(Submission.opportunity_id).where(
        Submission.target_site_id == site.id,
        Submission.status != SUB_PENDING,
        not_(transient),
    )

    # a captcha / JS-only form / paywall / a form with no URL field is the
    # same for every one of your sites, so it is not fetched again for them.
    # Failures that depend on this site's data (a required field it has no
    # value for, such as a phone) are NOT shared while another site has that
    # value. A required field no site record can fill (tool_name, a password
    # when no site has one) is the same for all of them.
    pre_send = and_(Submission.status == SUB_FAILED, Submission.attempts == 0)
    down_lately = and_(
        pre_send,
        or_(Submission.http_status.is_(None), Submission.http_status >= 500,
            Submission.http_status == 429),
        Submission.attempted_at >= utcnow() - timedelta(hours=SHARED_TRANSIENT_HOURS),
    )
    blocked_anywhere = select(Submission.opportunity_id).where(
        or_(
            Submission.status.in_(SITE_INDEPENDENT_SKIPS),
            and_(pre_send, Submission.http_status.in_([404, 405, 410])),
            and_(pre_send, Submission.http_status.in_([401, 403]),
                 Submission.attempted_at >= utcnow() - timedelta(days=14)),
            and_(pre_send, Submission.detail.like("TooManyRedirects%")),
            and_(pre_send, Submission.detail == "form has no field that accepts a website URL"),
            Submission.opportunity_id.in_(unfillable_everywhere(session)),
            down_lately,
        )
    )
    # a directory that turned down the forms of POST_FAIL_SITES of your sites
    # and accepted none is not sent the rest: each further POST is just
    # another rejected form in its logs
    refused_everyone = (
        select(Submission.opportunity_id)
        .where(Submission.attempts > 0)
        .group_by(Submission.opportunity_id)
        .having(
            func.sum(case((Submission.status == SUB_FAILED, 1), else_=0)) >= POST_FAIL_SITES,
            func.sum(case((Submission.status.in_([SUB_SUBMITTED, SUB_POSTING]), 1), else_=0)) == 0,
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
            Opportunity.id.notin_(refused_everyone),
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
    """Forms actually sent for this site today (skips are free)."""
    since = utcnow() - CAP_WINDOW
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


def priority_domains() -> set[str]:
    """Domains from SUBMIT_PRIORITY_DOMAINS (one per line, # comments ok)."""
    path = settings.submit_priority_domains
    if not path or not os.path.exists(path):
        return set()
    with open(path, encoding="utf-8-sig") as fh:
        return {ln.strip().lower().removeprefix("www.") for ln in fh
                if ln.strip() and not ln.lstrip().startswith("#")}


def order_sites(session: Session, sites: list[TargetSite]) -> list[TargetSite]:
    """Who gets the day's directory slots first.

    The per-directory daily caps are shared by every site, and with thousands
    of sites in id order the same first few hundred took every slot
    (2026-12-22). Priority domains go first; then the sites with the fewest
    submissions so far, so every site gets its turn."""
    prio = priority_domains()
    done = dict(session.execute(
        select(Submission.target_site_id, func.count(Submission.id)).group_by(Submission.target_site_id)
    ).all())
    return sorted(sites, key=lambda s: ((s.domain or "").lower().removeprefix("www.") not in prio,
                                        done.get(s.id, 0), s.id))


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

    stmt = select(TargetSite).where(TargetSite.enabled.is_(True), TargetSite.directories.is_(True))
    if site_id:
        stmt = stmt.where(TargetSite.id == site_id)
    sites = order_sites(session, list(session.execute(stmt).scalars()))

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
            # one listing per directory per site, however many of its pages
            # (category URLs, duplicates in the lists) are in the queue
            posted_hosts = _posted_hosts(session, site.id)
            directory_load = _directory_load_today(session)
            if not dry_run:
                # decide what is not worth a request before fetching anything:
                # with hundreds of sites most directories are full for the day
                queue = _drop_before_fetch(session, queue, site, posted_hosts,
                                           directory_load, summary)
                if not queue:
                    continue

            # Pass 1 - read every page at once (GET only, never posts). Most
            # pages die here on a captcha or a JavaScript form, so this is
            # where the time goes; one in-flight request per host.
            previews = _preview_all(client, queue, data, allow)

            # Pass 2 - in score order: record skips, send usable forms one at a
            # time (a fresh GET right before each POST keeps CSRF tokens valid),
            # and stop once `budget` forms have really been sent.
            sent = 0
            previewed_ok = 0          # dry run: forms that would be sent, this site
            for opp, target, preview in previews:
                if dry_run and previewed_ok >= budget:
                    break
                if not dry_run and sent >= budget:
                    break
                host = root_domain(host_of(target))

                if (not dry_run and preview.status == engine.SUB_PENDING_DRY
                        and directory_load.get(host, 0) >= settings.submitter_per_directory_daily):
                    # this directory has had its share today; leave the pair
                    # untouched so a later run picks it up
                    summary["deferred"] = summary.get("deferred", 0) + 1
                    continue
                if not dry_run and preview.status == engine.SUB_PENDING_DRY and host in posted_hosts:
                    result = engine.SubmitResult(
                        SUB_SKIPPED_DUPLICATE,
                        detail=f"this site already has a listing request at {host}",
                    )
                elif not dry_run and preview.status == engine.SUB_PENDING_DRY:
                    # Claim the pair BEFORE sending, and commit: if the process
                    # dies or the DB write fails after the POST, the row still
                    # says a form may have gone out and it is never resent.
                    claim = _record(session, opp, site, target, preview, SUB_POSTING, posted=True)
                    claim.detail = "form being sent - outcome unknown if this status remains"
                    session.commit()
                    result = engine.submit_one(client, target, data, dry_run=False, allow_blockers=allow)
                    if not result.posted:
                        # the fresh GET found something else (captcha, no form):
                        # nothing was sent after all, release the claim
                        claim.attempts = max(0, (claim.attempts or 1) - 1)
                else:
                    result = preview

                status = SUB_PENDING if result.status == engine.SUB_PENDING_DRY else result.status
                record = _record(session, opp, site, target, result, status, posted=False)
                sent += int(result.posted)
                previewed_ok += int(status == SUB_PENDING)
                if result.posted:
                    posted_hosts.add(host)
                    directory_load[host] = directory_load.get(host, 0) + 1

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
                # commit every result: progress survives an interruption and
                # the SQLite write lock is never held across network calls
                session.commit()

    return summary


def _target(opp) -> str:
    return opp.submission_url or opp.final_url or opp.url


def _drop_before_fetch(session: Session, queue, site, posted_hosts, directory_load, summary) -> list:
    """Live runs: drop pages that would not be sent anyway, without a GET.

    A directory this site already has a request at is recorded as a
    duplicate (final); a directory that has had its share of forms today is
    left untouched for a later run.
    """
    keep = []
    for opp in queue:
        target = _target(opp)
        host = root_domain(host_of(target))
        if host in posted_hosts:
            _record(session, opp, site, target, engine.SubmitResult(
                SUB_SKIPPED_DUPLICATE, detail=f"this site already has a listing request at {host}"),
                SUB_SKIPPED_DUPLICATE, posted=False)
            summary[SUB_SKIPPED_DUPLICATE] = summary.get(SUB_SKIPPED_DUPLICATE, 0) + 1
            summary["attempted"] += 1
        elif directory_load.get(host, 0) >= settings.submitter_per_directory_daily:
            summary["deferred"] = summary.get("deferred", 0) + 1
        else:
            keep.append(opp)
    session.commit()
    return keep


def _directory_load_today(session: Session) -> dict[str, int]:
    """Forms sent to each directory today, all sites together.

    A directory whose last POST_FAIL_SITES forms today were all turned down
    (typically a per-IP daily limit after a few accepted ones) counts as full
    for the day: it gets tomorrow's forms, not more rejected ones today.
    """
    since = utcnow() - CAP_WINDOW
    load: dict[str, int] = {}
    recent: dict[str, list[str]] = {}
    for url, status in session.execute(
        select(Submission.submit_url, Submission.status)
        .where(Submission.attempts > 0, Submission.attempted_at >= since)
        .order_by(Submission.attempted_at)
    ).all():
        if url:
            h = root_domain(host_of(url))
            load[h] = load.get(h, 0) + 1
            recent.setdefault(h, []).append(status)
    for h, statuses in recent.items():
        tail = statuses[-POST_FAIL_SITES:]
        if len(tail) == POST_FAIL_SITES and all(st == SUB_FAILED for st in tail):
            load[h] = max(load[h], settings.submitter_per_directory_daily)
    return load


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
        target = _target(opp)
        host = (urlsplit(target).hostname or "").lower()
        lock = throttle.acquire(host)
        try:
            return engine.submit_one(client, target, data, dry_run=True, allow_blockers=allow)
        finally:
            throttle.release(host, lock)

    with ThreadPoolExecutor(max_workers=settings.checker_concurrency) as pool:
        results = list(pool.map(one, queue))
    return [(opp, _target(opp), res) for opp, res in zip(queue, results)]


def _record(session: Session, opp, site, target: str, result, status: str,
            posted: bool | None = None) -> Submission:
    """Write one attempt; the dry-run row for the same pair is reused.

    ``posted`` overrides ``result.posted`` for the attempts counter: True when
    claiming a pair right before sending, False when writing the outcome of a
    send that was already counted by its claim.
    """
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
    count = result.posted if posted is None else posted
    record.attempts = (record.attempts or 0) + (1 if count else 0)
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
