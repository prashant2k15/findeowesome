"""Instant backlinks: request each template page for each of your sites, keep
only the pages that really link back.

Rules:
  * one GET per (template, site) pair, ever - the pair is unique in the DB
  * robots.txt honoured, one in-flight request per host, configurable gap
  * a template that only redirects to your site is NOT a backlink
  * a link counts only when an ``<a href>`` on the page points at your domain;
    it is then stored in the backlink tracker as already verified, and the
    tracker re-checks it on its normal schedule from then on
  * templates learn: after a template has been tried on ``learn_after`` sites
    without producing one link it is retired, so the next site skips it
"""
from __future__ import annotations

import json
import logging
import queue
import re
import threading
import time
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx
from selectolax.parser import HTMLParser
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.checkers.live_checker import MAX_BODY_BYTES, DomainThrottle, RobotsCache
from app.config import settings
from app.db.models import (
    IA_ERROR,
    IA_LINKED,
    IA_NOLINK,
    IA_REDIRECT,
    IA_ROBOTS,
    LINK_LIVE,
    LINK_MISSING,
    LINK_UNREACHABLE,
    Backlink,
    TPL_DEAD,
    TPL_NOLINK,
    TPL_UNTESTED,
    TPL_WORKS,
    InstantAttempt,
    LinkTemplate,
    TargetSite,
    utcnow,
)
from app.instant.templates import (expand, links_to_site, normalise, reject_reason, site_root,
                                   template_host)
from app.processors.url_cleaner import root_domain
from app.trackers.backlink_tracker import add_backlink

log = logging.getLogger(__name__)

PAGE_DEADLINE_SECONDS = 30
HOST_DOWN_AFTER = 2
# consecutive timeouts / 5xx from one host before the rest of its pages wait
# for a later run (not burnt: a busy host is usually fine again tomorrow)
HOST_SLOW_AFTER = 3
# returned by a page job started after the run's time budget: nothing is recorded
DEADLINE = object()

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)


# --- loading templates ----------------------------------------------------
def load_source(text: str, sample_domain: str | None = None) -> list[str]:
    """A source is a JSON list (of strings, or of {"url": ...} objects), a JSON
    object holding one, or one URL per line.

    Some public lists are written for a sample domain instead of a placeholder
    (``http://stats.example/h4link.duckdns.org``); ``sample_domain`` turns
    those back into ``{{DOMAIN}}`` templates.
    """
    text = (text or "").strip().lstrip("\ufeff")
    if not text:
        return []
    items: list[str] = []
    if text[0] in "[{":
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict):
            data = next((v for v in data.values() if isinstance(v, list)), [])
        for x in data or []:
            if isinstance(x, dict):
                x = x.get("url") or x.get("template")
            if isinstance(x, str):
                items.append(x.strip())
    if not items:
        # JavaScript tools: 'http://stats.example/' + domain + '/report'
        items = [a + "{{DOMAIN}}" + (c or "") for a, c in _JS_CONCAT.findall(text)]
    if len(items) < 5:
        # one URL per line, wherever it sits (numbered TSV, CSV, JS arrays)
        found = []
        for ln in text.splitlines():
            if ln.lstrip().startswith("#") and "http" not in ln[:3]:
                continue
            m = _URL_IN_LINE.search(ln)
            if m:
                found.append(m.group(0))
        items = items + found if items else found
    if sample_domain:
        items = [x.replace(sample_domain, "{{DOMAIN}}") for x in items]
    # other placeholder spellings seen in public lists
    items = [_ALT_PLACEHOLDER.sub("{{DOMAIN}}", x) for x in items]
    return list(dict.fromkeys(i for i in items if i))


_JS_CONCAT = re.compile(
    r"""['"](https?://[^'"\s]+)['"]\s*\+\s*[A-Za-z_]\w*(?:\s*\+\s*['"]([^'"\s]*)['"])?""")
_URL_IN_LINE = re.compile(r"""https?://[^\s"'<>`,|\t]+""")
_ALT_PLACEHOLDER = re.compile(r"(?<!\{)\{(?:url|host|domain|site)\}(?!\})|\[DOMAIN\]|%DOMAIN%", re.I)


def _source_spec(src) -> tuple[str, str | None]:
    if isinstance(src, dict):
        if src.get("file"):
            return "file:" + str(src["file"]), src.get("sample_domain")
        return str(src.get("url", "")), src.get("sample_domain")
    return str(src), None


def _read_source(client: httpx.Client, src: str) -> str:
    """A ``file:`` source is a list kept in the config folder; anything else is fetched."""
    if src.startswith("file:"):
        path = Path(src[5:])
        if not path.is_absolute():
            path = settings.config_dir / path
        return path.read_text(encoding="utf-8")
    r = client.get(src)
    r.raise_for_status()
    return r.text


def sync_templates(session: Session, sources: list, client: httpx.Client | None = None) -> dict:
    """Download every source list and store the templates worth trying.

    A template on a host whose every known template is already dead is not
    added: another spelling of a dead site is still a dead site.
    """
    own = client or httpx.Client(timeout=settings.request_timeout, follow_redirects=True)
    have = set(session.execute(select(LinkTemplate.template)).scalars())
    host_states: dict[str, set[str]] = {}
    for host, st in session.execute(select(LinkTemplate.host, LinkTemplate.status)):
        host_states.setdefault(host, set()).add(st)
    dead_hosts = {h for h, sts in host_states.items() if sts == {TPL_DEAD}}
    stats = {"seen": 0, "added": 0, "rejected": 0, "dead_host": 0, "sources_failed": 0}
    try:
        for spec in sources:
            src, sample = _source_spec(spec)
            try:
                items = load_source(_read_source(own, src), sample)
            except Exception as exc:
                log.warning("template source failed %s: %s", src, exc)
                stats["sources_failed"] += 1
                continue
            for raw in items:
                stats["seen"] += 1
                t = normalise(raw)
                if reject_reason(t):
                    stats["rejected"] += 1
                    continue
                if template_host(t) in dead_hosts:
                    stats["dead_host"] += 1
                    continue
                if t in have or len(t) > 1024:
                    continue
                have.add(t)
                session.add(LinkTemplate(template=t, host=template_host(t), source=src[:512]))
                stats["added"] += 1
        session.flush()
    finally:
        if client is None:
            own.close()
    return stats


# --- checking one page ----------------------------------------------------
@dataclass
class PageResult:
    status: str
    http_status: int | None = None
    final_url: str | None = None
    href: str | None = None
    rel: str | None = None
    dofollow: bool | None = None
    anchor: str | None = None
    detail: str = ""


def find_site_link(html: str, page_url: str, site_domain: str) -> dict | None:
    """The best <a href> on the page that points at the site: dofollow first."""
    best = None
    for a in HTMLParser(html or "").css("a[href]"):
        href = (a.attributes.get("href") or "").strip()
        if not href or href.startswith(("#", "mailto:", "javascript:", "tel:")):
            continue
        absolute = urljoin(page_url, href)
        host = (urlsplit(absolute).hostname or "").lower()
        if not links_to_site(host, site_domain):
            continue
        rel = (a.attributes.get("rel") or "").lower().strip()
        dofollow = not any(t in rel.split() for t in ("nofollow", "ugc", "sponsored"))
        found = {"href": absolute, "rel": rel or None, "dofollow": dofollow,
                 "anchor": a.text(strip=True)[:255]}
        if dofollow:
            return found
        best = best or found
    return best


def check_page(client: httpx.Client, url: str, site_domain: str) -> PageResult:
    try:
        with client.stream("GET", url) as resp:
            code = resp.status_code
            final = str(resp.url)
            if code >= 400:
                return PageResult(IA_ERROR, code, final, detail=f"HTTP {code}")
            body = b""
            # a server can drip bytes forever under the per-read timeout:
            # cap the whole download too
            deadline = time.monotonic() + PAGE_DEADLINE_SECONDS
            for chunk in resp.iter_bytes(32_768):
                body += chunk
                if len(body) >= MAX_BODY_BYTES * 3 or time.monotonic() > deadline:
                    break
    except Exception as exc:
        return PageResult(IA_ERROR, detail=f"{type(exc).__name__}: {exc}"[:200])
    return judge_page(code, final, body.decode("utf-8", "ignore"), site_domain)


def judge_page(code: int | None, final: str, html: str, site_domain: str) -> PageResult:
    """A loaded page (fetched, or rendered by the browser lane): does it link to the site?"""
    if code is not None and code >= 400:
        return PageResult(IA_ERROR, code, final, detail=f"HTTP {code}")
    if links_to_site((urlsplit(final).hostname or "").lower(), site_domain):
        return PageResult(IA_REDIRECT, code, final, detail="only redirects to the site")

    found = find_site_link(html, final, site_domain)
    if not found:
        return PageResult(IA_NOLINK, code, final, detail="page has no link to the site")
    return PageResult(IA_LINKED, code, final, href=found["href"], rel=found["rel"],
                      dofollow=found["dofollow"], anchor=found["anchor"])


# A failure that will not change for the next site: retire the template at once
# instead of paying for it again (timeouts and 5xx are given a second chance).
PERMANENT_ERRORS = (
    "ConnectError", "ConnectTimeout", "UnsupportedProtocol", "InvalidURL",
    "TooManyRedirects", "HTTP 400", "HTTP 401", "HTTP 403", "HTTP 404", "HTTP 410",
)


def is_permanent(res: PageResult) -> bool:
    if res.status in (IA_ROBOTS, IA_REDIRECT):
        return True
    return res.status == IA_ERROR and res.detail.startswith(PERMANENT_ERRORS)


# --- the run --------------------------------------------------------------
class _Completer:
    """Run page jobs, yield (site_id, result or the exception) as each finishes.

    pooled (default): one pool task per page; the per-host throttle keeps one
    request per host in flight, and a job waiting for its host holds a thread.
    per_host (slow lane): one task per host working its pages in order, so a
    host paused for a cooldown blocks only its own thread, never the pool.
    """

    def __init__(self, jobs: list, work, workers: int, per_host: bool = False) -> None:
        self.jobs, self.work, self.per_host = jobs, work, per_host
        self.groups: dict[str, list] = {}
        if per_host:
            for j in jobs:
                self.groups.setdefault((urlsplit(j[3]).hostname or "").lower(), []).append(j)
            workers = min(workers, len(self.groups))
        self.pool = ThreadPoolExecutor(max_workers=max(1, workers))

    def __enter__(self):
        return self._pooled() if not self.per_host else self._by_host()

    def __exit__(self, *exc) -> bool:
        self.pool.shutdown(wait=True)
        return False

    def _pooled(self):
        futures = {self.pool.submit(self.work, *j): j[0] for j in self.jobs}
        for fut in as_completed(futures):
            try:
                yield futures[fut], fut.result()
            except Exception as exc:
                yield futures[fut], exc

    def _by_host(self):
        results: queue.Queue = queue.Queue()

        def run_host(host_jobs: list) -> None:
            for j in host_jobs:
                try:
                    results.put((j[0], self.work(*j)))
                except Exception as exc:
                    results.put((j[0], exc))

        for host_jobs in self.groups.values():
            self.pool.submit(run_host, host_jobs)
        for _ in range(len(self.jobs)):
            yield results.get()


def _queue(session: Session, site: TargetSite, limit: int | None) -> list[LinkTemplate]:
    done = select(InstantAttempt.template_id).where(InstantAttempt.target_site_id == site.id)
    stmt = (
        select(LinkTemplate)
        .where(LinkTemplate.status.in_([TPL_WORKS, TPL_UNTESTED]), LinkTemplate.id.notin_(done),
               # pages that draw their link with JavaScript go to the browser lane
               LinkTemplate.needs_browser.is_not(True))
        # proven templates first, then untested
        .order_by((LinkTemplate.status == TPL_WORKS).desc(), LinkTemplate.links.desc(), LinkTemplate.id)
    )
    roots = linked_roots(session, site)
    queue = [t for t in session.execute(stmt).scalars() if root_domain(t.host or "") not in roots]
    return queue[:limit] if limit else queue


def linked_roots(session: Session, site: TargetSite) -> set[str]:
    """Report sites that already link to this site.

    One link per report site is the link: the other spellings of its URL
    (http/https, www, ?url=x vs ?url=http://x) are the same page.
    """
    linked = set(session.execute(
        select(LinkTemplate.host)
        .join(InstantAttempt, InstantAttempt.template_id == LinkTemplate.id)
        .where(InstantAttempt.target_site_id == site.id, InstantAttempt.status == IA_LINKED)
    ).scalars())
    return {root_domain(h) for h in linked if h}


def record_result(session: Session, summary: dict, tpl: LinkTemplate, site: TargetSite,
                  page: str, res: PageResult, learn_after: int) -> bool:
    """Store one page result: the attempt, what the template learnt, the backlink.

    Returns False when nothing was stored (a proven template failing is tried
    again by a later run instead of burning the pair).
    """
    if res.status == IA_ERROR and tpl.links > 0:
        # a template that is known to work just failed: do not
        # burn this pair, a later run tries it again
        summary["retry_later"] = summary.get("retry_later", 0) + 1
        return False
    att = InstantAttempt(
        template_id=tpl.id, target_site_id=site.id, page_url=page[:2048],
        final_url=(res.final_url or "")[:2048] or None, status=res.status,
        http_status=res.http_status, link_href=res.href, is_dofollow=res.dofollow,
        detail=res.detail[:1000] or None,
    )
    session.add(att)
    summary["attempted"] += 1
    summary[res.status] = summary.get(res.status, 0) + 1

    tpl.tries += 1
    tpl.last_tried = utcnow()
    if res.status == IA_LINKED:
        tpl.links += 1
        tpl.dofollow_links += int(bool(res.dofollow))
        tpl.status = TPL_WORKS
        summary["dofollow"] += int(bool(res.dofollow))
        link = add_backlink(session, res.final_url or page, res.href,
                            anchor=site.title, project=f"instant:{site.domain}"[:64],
                            notes=f"instant template #{tpl.id}")
        if link is not None:
            link.status = LINK_LIVE
            link.http_status = res.http_status
            link.is_dofollow = res.dofollow
            link.rel = (res.rel or None) and res.rel[:128]
            link.anchor_found = res.anchor or None
            link.first_seen_live = link.first_seen_live or utcnow()
            link.last_checked = utcnow()
            link.check_count = (link.check_count or 0) + 1
            session.flush()
            att.backlink_id = link.id
    elif tpl.links == 0 and (tpl.tries >= learn_after or is_permanent(res)):
        tpl.status = TPL_NOLINK if res.status == IA_NOLINK else TPL_DEAD
    session.flush()
    return True


def run(
    session: Session,
    site_id: int | None = None,
    limit: int | None = None,
    workers: int | None = None,
    learn_after: int = 2,
    commit_every: int = 1,
    sites_per_batch: int = 1,
    proven_only: bool = False,
    delay: float | None = None,
    cooldown: float = 0.0,
    max_cooldowns: int = 0,
    minutes: float | None = None,
) -> dict:
    """One pass over every enabled site's untried (site, template) pairs.

    Slow lane (proven_only + delay + cooldown): busy report hosts (429s, 403
    walls, timeouts) trip the per-run breaker after HOST_SLOW_AFTER errors and
    their pairs wait for "a later run" -- which trips them again, so ~25k pairs
    sat in retry_later every day (2026-12-22). With a cooldown, a tripped host
    is paused for `cooldown` seconds and then tried again (up to
    `max_cooldowns` times per host) instead of being given up for the run.
    `minutes` stops starting new pages after that long; the rest are left
    untouched for the next run (nothing is recorded for them).
    """
    stmt = select(TargetSite).where(TargetSite.enabled.is_(True))
    if site_id:
        stmt = stmt.where(TargetSite.id == site_id)
    sites = list(session.execute(stmt).scalars())
    summary: dict[str, int] = {"sites": len(sites), "attempted": 0, IA_LINKED: 0, "dofollow": 0}
    if not sites:
        return summary

    throttle = DomainThrottle(settings.per_domain_delay if delay is None else delay)
    stop_at = time.monotonic() + minutes * 60 if minutes else None
    headers = {
        "User-Agent": settings.submitter_user_agent or BROWSER_UA,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.9",
    }
    # dead report sites are common; a short connect timeout keeps the run moving
    timeout = httpx.Timeout(settings.instant_timeout, connect=min(8, settings.instant_timeout))
    with httpx.Client(timeout=timeout, headers=headers,
                      follow_redirects=True, max_redirects=5, verify=False) as client:
        robots = RobotsCache(client)

        # host-level circuit breaker: public lists carry dozens of spellings
        # of the same site; once a host has refused connections twice in this
        # run, its remaining templates are not each made to wait for a timeout
        host_down: dict[str, int] = {}
        host_slow: dict[str, int] = {}     # consecutive timeouts / 5xx
        host_cooled: dict[str, int] = {}   # cooldowns used per host (slow lane)
        host_resume: dict[str, float] = {} # monotonic time a cooled host may go again
        host_guard = threading.Lock()

        # (site id, report site) pairs that already gave a link in this run
        linked_here: set[tuple[int, str]] = set()

        def slow_tripped(host: str) -> bool:
            """Caller holds host_guard. A slow host either cools down (slow
            lane) or stays tripped for the rest of the run."""
            if host_slow.get(host, 0) < HOST_SLOW_AFTER:
                return False
            if cooldown > 0 and host_cooled.get(host, 0) < max_cooldowns:
                host_cooled[host] = host_cooled.get(host, 0) + 1
                host_slow[host] = 0
                host_resume[host] = time.monotonic() + cooldown
                log.info("instant: %s refusing us - pause %ds (cooldown %d/%d)",
                         host, int(cooldown), host_cooled[host], max_cooldowns)
                return False
            return True

        def work(site_id: int, tpl_id: int, template: str, page: str, domain: str):
            host = (urlsplit(page).hostname or "").lower()
            key = (site_id, root_domain(host))
            if stop_at and time.monotonic() > stop_at:
                return tpl_id, page, DEADLINE
            with host_guard:
                if host_down.get(host, 0) >= HOST_DOWN_AFTER:
                    return tpl_id, page, PageResult(IA_ERROR, detail="ConnectError: host down in this run")
                if slow_tripped(host):
                    return tpl_id, page, PageResult(IA_ERROR, detail="ReadTimeout: host failing in this run")
            if not robots.allowed(page):
                return tpl_id, page, PageResult(IA_ROBOTS, detail="robots.txt disallows")
            lock = throttle.acquire(host)
            try:
                # a cooled-down host: this job holds the host's only slot, so
                # sleeping here pauses just that host
                wait = host_resume.get(host, 0.0) - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                if stop_at and time.monotonic() > stop_at:
                    return tpl_id, page, DEADLINE
                # re-check: the host may have tripped while this job waited
                # for its turn (dozens of its pages can be queued behind it)
                with host_guard:
                    if key in linked_here:
                        return tpl_id, page, None     # same report site, already linked
                    if host_down.get(host, 0) >= HOST_DOWN_AFTER:
                        tripped = PageResult(IA_ERROR, detail="ConnectError: host down in this run")
                    elif slow_tripped(host):
                        tripped = PageResult(IA_ERROR, detail="ReadTimeout: host failing in this run")
                    else:
                        tripped = None
                if tripped is None and host_resume.get(host, 0.0) > time.monotonic():
                    # cooldown just started by slow_tripped(): wait it out here
                    time.sleep(max(0.0, host_resume[host] - time.monotonic()))
                res = tripped or check_page(client, page, domain)
            finally:
                throttle.release(host, lock)
            if tripped:
                return tpl_id, page, res
            with host_guard:
                if res.status == IA_ERROR and res.detail.startswith(("ConnectError", "ConnectTimeout")):
                    host_down[host] = host_down.get(host, 0) + 1
                elif res.status == IA_ERROR:
                    # timeouts, 5xx, 403 walls: a run of them means the host
                    # is refusing us right now, whatever the page
                    host_slow[host] = host_slow.get(host, 0) + 1
                else:
                    host_slow[host] = 0
                if res.status == IA_LINKED:
                    linked_here.add(key)
            return tpl_id, page, res

        # Several sites share one pool: the per-host throttle still keeps one
        # request per host in flight, but a slow host no longer makes every
        # other host wait for each single site to finish.
        batch = max(1, sites_per_batch)
        for start in range(0, len(sites), batch):
            chunk = sites[start:start + batch]
            jobs, tpls, site_of = [], {}, {}
            trial: dict[int, int] = {}     # untested template -> sites it is queued for
            for site in chunk:
                domain = site_root(site.url)
                queue = _queue(session, site, limit)
                for t in queue:
                    if proven_only and t.status != TPL_WORKS:
                        continue
                    if t.status == TPL_UNTESTED:
                        # an unproven template is tried on `learn_after` sites
                        # first; only once it links do the other sites get it
                        if trial.get(t.id, 0) >= learn_after:
                            continue
                        trial[t.id] = trial.get(t.id, 0) + 1
                    tpls[t.id] = t
                    jobs.append((site.id, t.id, t.template, expand(t.template, site.url), domain))
                site_of[site.id] = site
            log.info("instant: sites %d-%d of %d - %d pages to try",
                     start + 1, start + len(chunk), len(sites), len(jobs))

            # handle each page as soon as it answers: one slow host must
            # not hold every other result (and the DB commit) hostage
            with _Completer(jobs, work, workers or settings.checker_concurrency,
                            per_host=cooldown > 0) as done:
                for sid, out in done:
                    site = site_of[sid]
                    if isinstance(out, Exception):  # never lose the run to one page
                        log.warning("instant page crashed: %s", out)
                        continue
                    tpl_id, page, res = out
                    tpl = tpls[tpl_id]
                    if res is None:
                        summary["same_page_skipped"] = summary.get("same_page_skipped", 0) + 1
                        continue
                    if res is DEADLINE:
                        summary["left_for_next_run"] = summary.get("left_for_next_run", 0) + 1
                        continue
                    if not record_result(session, summary, tpl, site, page, res, learn_after):
                        continue
                    session.flush()
                    # commit per result by default: SQLite has one writer, and
                    # results can be minutes apart at the slow tail of a batch,
                    # so a lock held "until 25 results" starves other jobs
                    if summary["attempted"] % commit_every == 0:
                        session.commit()
            session.commit()
            log.info("instant: sites %d-%d done", start + 1, start + len(chunk))
    return summary


def status(session: Session) -> dict:
    tpl = dict(session.execute(
        select(LinkTemplate.status, func.count(LinkTemplate.id)).group_by(LinkTemplate.status)).all())
    att = dict(session.execute(
        select(InstantAttempt.status, func.count(InstantAttempt.id)).group_by(InstantAttempt.status)).all())
    per_site = session.execute(
        select(TargetSite.domain, func.count(InstantAttempt.id))
        .join(InstantAttempt, InstantAttempt.target_site_id == TargetSite.id)
        .where(InstantAttempt.status == IA_LINKED)
        .group_by(TargetSite.domain)
    ).all()
    return {"templates": tpl, "attempts": att, "linked_per_site": dict(per_site)}


def verify(session: Session, max_age_hours: float | None = None, workers: int | None = None) -> dict:
    """Load every instant backlink page again; is the link still there?

    The page is fetched at the exact URL it was found on (not the canonical
    https form the tracker stores), and any link to the site counts, which is
    how it was accepted in the first place. A page that answers but no longer
    links is ``missing``; one that fails to load is ``unreachable``.
    """
    stmt = select(Backlink).where(Backlink.project.like("instant:%"))
    if max_age_hours is not None:
        cutoff = utcnow() - timedelta(hours=max_age_hours)
        stmt = stmt.where((Backlink.last_checked.is_(None)) | (Backlink.last_checked < cutoff))
    links = list(session.execute(stmt).scalars())
    summary = {"checked": 0, "live": 0, "missing": 0, "unreachable": 0, "lost": 0}
    if not links:
        return summary

    page_of: dict[int, str] = {}
    browser_tpls = set(session.execute(
        select(LinkTemplate.id).where(LinkTemplate.needs_browser.is_(True))).scalars())
    browser_links: set[int] = set()
    for att in session.execute(
        select(InstantAttempt).where(InstantAttempt.status == IA_LINKED,
                                     InstantAttempt.backlink_id.in_([b.id for b in links]))
    ).scalars():
        page_of.setdefault(att.backlink_id, att.final_url or att.page_url)
        if att.template_id in browser_tpls:
            browser_links.add(att.backlink_id)
    # a plain fetch never sees a link drawn by JavaScript: it would call every
    # browser-lane link missing, so those are left to the browser lane
    links = [b for b in links if b.id not in browser_links]
    if not links:
        return summary

    throttle = DomainThrottle(settings.per_domain_delay)
    timeout = httpx.Timeout(settings.instant_timeout, connect=min(8, settings.instant_timeout))
    headers = {"User-Agent": settings.submitter_user_agent or BROWSER_UA,
               "Accept": "text/html,application/xhtml+xml", "Accept-Language": "en-US,en;q=0.9"}
    with httpx.Client(timeout=timeout, headers=headers, follow_redirects=True,
                      max_redirects=5, verify=False) as client:

        def one(link: Backlink):
            page = page_of.get(link.id, link.source_url)
            host = (urlsplit(page).hostname or "").lower()
            lock = throttle.acquire(host)
            try:
                return link, check_page(client, page, link.target_domain)
            finally:
                throttle.release(host, lock)

        with ThreadPoolExecutor(max_workers=workers or settings.checker_concurrency) as pool:
            results = list(pool.map(one, links))

    for link, res in results:
        was_live = link.status == LINK_LIVE
        link.last_checked = utcnow()
        link.check_count = (link.check_count or 0) + 1
        link.http_status = res.http_status
        summary["checked"] += 1
        if res.status == IA_LINKED:
            link.status = LINK_LIVE
            link.is_dofollow = res.dofollow
            link.rel = (res.rel or None) and res.rel[:128]
            link.anchor_found = res.anchor or link.anchor_found
            link.lost_at = None
            summary["live"] += 1
        elif res.status == IA_ERROR:
            link.status = LINK_UNREACHABLE
            summary["unreachable"] += 1
        else:
            link.status = LINK_MISSING
            summary["missing"] += 1
            if was_live:
                link.lost_at = utcnow()
                summary["lost"] += 1
    session.flush()
    return summary
