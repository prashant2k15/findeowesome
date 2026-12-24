"""Browser lane: report pages that draw their link with JavaScript.

Some report sites (1whois.ru, webscore.app, pingmylinks.com, ...) send a page
shell and fill it in with JavaScript, so a plain fetch never sees the link and
the template was retired as ``nolink``. Search engines render JavaScript, so
those links count. This lane loads such pages in headless Chromium and judges
the rendered HTML exactly as ``runner.check_page`` judges a fetched page; the
results are stored the same way (``runner.record_result``).

A real browser per page is slow, so the lane only runs templates flagged
``needs_browser`` (see :func:`mark`), keeps one page at a time per report host
with a gap between them, and leaves a host for a later run once it keeps
failing. Nothing is posted: one page load per site, like the plain lane.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

import httpx
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.checkers.live_checker import RobotsCache
from app.config import settings
from app.db.models import (
    IA_ERROR,
    IA_LINKED,
    IA_ROBOTS,
    TPL_UNTESTED,
    TPL_WORKS,
    InstantAttempt,
    LinkTemplate,
    TargetSite,
)
from app.instant.runner import (
    BROWSER_UA,
    HOST_SLOW_AFTER,
    PageResult,
    judge_page,
    linked_roots,
    record_result,
)
from app.instant.templates import expand, site_root
from app.processors.url_cleaner import root_domain

log = logging.getLogger(__name__)

# url -> (http status, final url, rendered html); raises when the page fails
Render = Callable[[str, str], Awaitable[tuple[int | None, str, str]]]


def mark(session: Session, template_ids: list[int]) -> int:
    """Hand templates to the browser lane.

    A template retired as ``nolink`` by the plain lane is tried again from
    scratch: its old no-link attempts were judged on HTML without the scripts,
    so they are dropped and the template goes back to ``untested``.
    """
    tpls = list(session.execute(select(LinkTemplate).where(LinkTemplate.id.in_(template_ids))).scalars())
    for tpl in tpls:
        tpl.needs_browser = True
        if tpl.status != TPL_WORKS:
            tpl.status = TPL_UNTESTED
            tpl.tries = 0
        session.execute(delete(InstantAttempt).where(InstantAttempt.template_id == tpl.id,
                                                     InstantAttempt.status != IA_LINKED))
    session.flush()
    return len(tpls)


def _error(exc: Exception) -> PageResult:
    """Playwright errors in the words the plain lane uses, so learning matches."""
    msg = f"{type(exc).__name__}: {exc}".splitlines()[0][:200]
    if any(k in msg for k in ("ERR_NAME_NOT_RESOLVED", "ERR_CONNECTION_REFUSED",
                              "ERR_ADDRESS_UNREACHABLE", "ERR_CONNECTION_RESET")):
        return PageResult(IA_ERROR, detail="ConnectError: " + msg)
    if "Timeout" in msg:
        return PageResult(IA_ERROR, detail="ReadTimeout: " + msg)
    return PageResult(IA_ERROR, detail=msg)


def _link_selector(domain: str) -> str:
    """CSS for a link that points at the site itself, not a share/lookup link carrying it."""
    d = domain.replace('"', "")
    return ", ".join(f'a[href^="{scheme}://{w}{d}"]' for scheme in ("http", "https") for w in ("", "www."))


def run(
    session: Session,
    workers: int | None = None,
    minutes: float | None = None,
    sites_per_batch: int = 100,
    learn_after: int = 2,
    delay: float | None = None,
    render: Render | None = None,
) -> dict:
    """Render every browser-lane template page for every enabled site, keep the links.

    ``render`` is for tests; by default pages are loaded in headless Chromium.
    """
    tpls = list(session.execute(
        select(LinkTemplate).where(LinkTemplate.needs_browser.is_(True),
                                   LinkTemplate.status.in_([TPL_WORKS, TPL_UNTESTED]))
        .order_by(LinkTemplate.id)).scalars())
    summary: dict = {"templates": len(tpls), "attempted": 0, IA_LINKED: 0, "dofollow": 0}
    if not tpls:
        return summary
    sites = list(session.execute(
        select(TargetSite).where(TargetSite.enabled.is_(True)).order_by(TargetSite.id)).scalars())
    summary["sites"] = len(sites)
    stop_at = time.monotonic() + minutes * 60 if minutes else None
    gap = settings.per_domain_delay if delay is None else delay

    async def main() -> None:
        if render is not None:
            await _lane(session, tpls, sites, summary, render, workers, stop_at, gap,
                        sites_per_batch, learn_after)
            return
        from playwright.async_api import async_playwright

        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True, executable_path=settings.browser_executable or None)
            ctx = await browser.new_context(user_agent=BROWSER_UA, ignore_https_errors=True,
                                            locale="en-US")

            async def skip_heavy(route):
                if route.request.resource_type in ("image", "media", "font"):
                    await route.abort()
                else:
                    await route.continue_()

            await ctx.route("**/*", skip_heavy)
            timeout_ms = settings.browser_page_seconds * 1000

            async def chromium(url: str, domain: str = "") -> tuple[int | None, str, str]:
                page = await ctx.new_page()
                try:
                    resp = await page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
                    try:  # done the moment the report draws the link, else let its scripts settle
                        if domain:
                            await page.wait_for_selector(_link_selector(domain), state="attached",
                                                         timeout=10_000)
                        else:
                            await page.wait_for_load_state("networkidle", timeout=10_000)
                    except Exception:
                        pass
                    return (resp.status if resp else None), page.url, await page.content()
                finally:
                    await page.close()

            try:
                await _lane(session, tpls, sites, summary, chromium, workers, stop_at, gap,
                            sites_per_batch, learn_after)
            finally:
                await browser.close()

    asyncio.run(main())
    session.commit()
    return summary


async def _lane(session, tpls, sites, summary, render: Render, workers, stop_at, gap,
                sites_per_batch, learn_after) -> None:
    tpl_ids = [t.id for t in tpls]
    tried = set(session.execute(
        select(InstantAttempt.template_id, InstantAttempt.target_site_id)
        .where(InstantAttempt.template_id.in_(tpl_ids))).tuples())
    sem = asyncio.Semaphore(workers or settings.browser_workers)
    failing: dict[str, int] = {}     # consecutive errors per host
    linked_here: set[tuple[int, str]] = set()
    headers = {"User-Agent": settings.submitter_user_agent or BROWSER_UA}

    with httpx.Client(timeout=10, headers=headers, follow_redirects=True, verify=False) as client:
        robots = RobotsCache(client)

        async def one_host(jobs: list) -> None:
            for site, tpl, page, domain in jobs:
                host = (urlsplit(page).hostname or "").lower()
                key = (site.id, root_domain(host))
                if stop_at and time.monotonic() > stop_at:
                    summary["left_for_next_run"] = summary.get("left_for_next_run", 0) + 1
                    continue
                if failing.get(host, 0) >= HOST_SLOW_AFTER or tpl.status not in (TPL_WORKS, TPL_UNTESTED):
                    summary["retry_later"] = summary.get("retry_later", 0) + 1
                    continue
                if key in linked_here:
                    summary["same_page_skipped"] = summary.get("same_page_skipped", 0) + 1
                    continue
                if not robots.allowed(page):
                    res = PageResult(IA_ROBOTS, detail="robots.txt disallows")
                else:
                    async with sem:
                        began = time.monotonic()
                        try:
                            code, final, html = await render(page, domain)
                            res = judge_page(code, final, html, domain)
                        except Exception as exc:  # one page never stops the lane
                            res = _error(exc)
                    log.info("browser lane: %s %s (%.0fs)%s", res.status, page, time.monotonic() - began,
                             f" - {res.detail}" if res.status == IA_ERROR else "")
                    failing[host] = failing.get(host, 0) + 1 if res.status == IA_ERROR else 0
                if record_result(session, summary, tpl, site, page, res, learn_after):
                    tried.add((tpl.id, site.id))
                    if res.status == IA_LINKED:
                        linked_here.add(key)
                    session.commit()
                if gap:
                    await asyncio.sleep(gap)

        for start in range(0, len(sites), max(1, sites_per_batch)):
            chunk = sites[start:start + sites_per_batch]
            by_host: dict[str, list] = {}
            trial: dict[int, int] = {}
            for site in chunk:
                roots = linked_roots(session, site)
                domain = site_root(site.url)
                for tpl in tpls:
                    if (tpl.id, site.id) in tried or root_domain(tpl.host or "") in roots:
                        continue
                    if tpl.status == TPL_UNTESTED:
                        # proven on `learn_after` sites before the rest get it
                        if trial.get(tpl.id, 0) >= learn_after:
                            continue
                        trial[tpl.id] = trial.get(tpl.id, 0) + 1
                    elif tpl.status != TPL_WORKS:
                        continue
                    page = expand(tpl.template, site.url)
                    by_host.setdefault((urlsplit(page).hostname or "").lower(), []).append(
                        (site, tpl, page, domain))
            n = sum(len(j) for j in by_host.values())
            log.info("browser lane: sites %d-%d of %d - %d pages", start + 1,
                     start + len(chunk), len(sites), n)
            if n:
                await asyncio.gather(*(one_host(j) for j in by_host.values()))
            if stop_at and time.monotonic() > stop_at:
                break
