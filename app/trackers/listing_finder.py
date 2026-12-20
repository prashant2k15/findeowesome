"""Find the listing a directory published after a submission was accepted.

A submission's reply page ("thank you, awaiting approval") never holds the
link, and the page that will hold it is unknown until a moderator approves it.
Most directory scripts have a search box, so the finder asks the directory
itself: it searches for your domain (the site's own search form first, then
the URL patterns common scripts use) and looks for an <a href> to your domain
in the results.

States of a submission backlink:
  pending  - accepted by the form, not seen yet (the directory may not have
             approved it yet; this is normal for days or weeks)
  live     - the listing was found; source_url now points at that page
  missing  - not found within SUBMISSION_APPROVAL_DAYS: treat as not approved
"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import quote, urljoin, urlsplit

import httpx
from selectolax.parser import HTMLParser
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.checkers.live_checker import DomainThrottle
from app.config import settings
from app.db.models import LINK_LIVE, LINK_MISSING, LINK_PENDING, Backlink, Submission, utcnow
from app.processors.url_cleaner import canonical_url

log = logging.getLogger(__name__)

SEARCH_NAMES = ("q", "s", "search", "query", "keyword", "keywords", "term", "k", "words")
SEARCH_PATTERNS = (
    "/search.php?search={q}", "/search.php?q={q}", "/search?q={q}", "/?s={q}",
    "/index.php?search={q}", "/search/?q={q}", "/search.html?q={q}",
)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


def _search_form_urls(html: str, base: str, domain: str) -> list[str]:
    """GET URLs for the page's own search form(s), filled with the domain."""
    out = []
    for form in HTMLParser(html or "").css("form"):
        if (form.attributes.get("method") or "get").lower() != "get":
            continue
        texts = [i for i in form.css("input") if (i.attributes.get("type") or "text").lower()
                 in ("text", "search")]
        named = [i for i in texts if (i.attributes.get("name") or "").lower() in SEARCH_NAMES]
        box = (named or (texts if len(texts) == 1 else []))
        if not box:
            continue
        name = box[0].attributes.get("name")
        if not name:
            continue
        action = urljoin(base, form.attributes.get("action") or base)
        params = [f"{quote(name)}={quote(domain)}"]
        for h in form.css('input[type="hidden"]'):
            if h.attributes.get("name"):
                params.append(f"{quote(h.attributes['name'])}={quote(h.attributes.get('value') or '')}")
        sep = "&" if "?" in action else "?"
        out.append(action + sep + "&".join(params))
    return out


def _link_to(html: str, page_url: str, domain: str) -> dict | None:
    for a in HTMLParser(html or "").css("a[href]"):
        href = urljoin(page_url, (a.attributes.get("href") or "").strip())
        host = (urlsplit(href).hostname or "").lower()
        if host == domain or host.endswith("." + domain):
            rel = (a.attributes.get("rel") or "").lower()
            return {"href": href, "rel": rel or None,
                    "dofollow": not any(t in rel.split() for t in ("nofollow", "ugc", "sponsored")),
                    "anchor": a.text(strip=True)[:255]}
    return None


def find_listing(client: httpx.Client, directory_url: str, domain: str) -> tuple[str, dict] | None:
    """Search the directory for the domain; return (page_url, link) if listed."""
    parts = urlsplit(directory_url)
    root = f"{parts.scheme or 'https'}://{parts.netloc}"
    candidates: list[str] = []
    try:
        home = client.get(root + "/")
        if home.status_code < 400:
            root = f"{urlsplit(str(home.url)).scheme}://{urlsplit(str(home.url)).netloc}"
            candidates += _search_form_urls(home.text, str(home.url), domain)
    except Exception:
        pass
    candidates += [root + p.format(q=quote(domain)) for p in SEARCH_PATTERNS]

    seen = set()
    for url in candidates:
        if url in seen:
            continue
        seen.add(url)
        try:
            r = client.get(url)
        except Exception:
            continue
        if r.status_code >= 400:
            continue
        # a search page that just echoes the query back links nowhere; we
        # need an actual <a href> to the domain
        found = _link_to(r.text, str(r.url), domain)
        if found:
            return str(r.url), found
    return None


def check_submissions(session: Session, limit: int | None = None) -> dict:
    """Look for the listing of every accepted, not-yet-found submission."""
    rows = list(session.execute(
        select(Backlink).where(Backlink.project.like("submission:%"),
                               Backlink.status == LINK_PENDING)
        # never-checked first, then the longest-waiting: with more than
        # `limit` pending, every one still gets its turn
        .order_by(Backlink.last_checked.is_(None).desc(), Backlink.last_checked.asc())
        .limit(limit or 500)
    ).scalars())
    summary = {"checked": 0, "found": 0, "still_pending": 0, "expired": 0}
    if not rows:
        return summary

    throttle = DomainThrottle(settings.per_domain_delay)
    with httpx.Client(timeout=settings.request_timeout, follow_redirects=True, verify=False,
                      headers={"User-Agent": UA, "Accept": "text/html"}) as client:

        def one(b: Backlink):
            host = (urlsplit(b.source_url).hostname or "").lower()
            lock = throttle.acquire(host)
            try:
                return b, find_listing(client, b.source_url, b.target_domain)
            finally:
                throttle.release(host, lock)

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(one, rows))

    expiry = utcnow() - timedelta(days=settings.submission_approval_days)
    for b, hit in results:
        summary["checked"] += 1
        b.last_checked = utcnow()
        b.check_count = (b.check_count or 0) + 1
        if hit:
            page, link = hit
            src = canonical_url(page) or page
            # store the href actually found, so the tracker's exact-URL check
            # later looks for the same link (mine.com/about, www., ...)
            tgt = canonical_url(link["href"]) or link["href"]
            clash = session.execute(select(Backlink).where(
                Backlink.source_url == src, Backlink.target_url == tgt,
                Backlink.id != b.id)).scalar_one_or_none()
            if clash is not None:
                # the same listing is already tracked (two pages of one
                # directory were submitted before per-host dedupe existed):
                # point the submissions at that row and drop this one
                for sub in session.execute(
                        select(Submission).where(Submission.backlink_id == b.id)).scalars():
                    sub.backlink_id = clash.id
                if clash.status != LINK_LIVE:
                    clash.status = LINK_LIVE
                    clash.first_seen_live = clash.first_seen_live or utcnow()
                session.delete(b)
                summary["found"] += 1
                continue
            b.source_url = src
            b.target_url = tgt
            b.status = LINK_LIVE
            b.is_dofollow = link["dofollow"]
            b.rel = link["rel"]
            b.anchor_found = link["anchor"] or None
            b.first_seen_live = b.first_seen_live or utcnow()
            b.notes = ((b.notes or "") + f" | listing found {utcnow():%Y-%m-%d}").strip(" |")
            summary["found"] += 1
        elif b.created_at and _aware(b.created_at) < expiry:
            b.status = LINK_MISSING
            summary["expired"] += 1
        else:
            summary["still_pending"] += 1
    session.flush()
    return summary


def _aware(dt):
    from datetime import timezone
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
