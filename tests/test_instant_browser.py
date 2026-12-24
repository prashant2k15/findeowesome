"""Browser lane: report pages whose link only exists after JavaScript runs."""
from __future__ import annotations

import httpx
import pytest
import respx
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db.models import (
    IA_LINKED,
    IA_NOLINK,
    TPL_NOLINK,
    TPL_UNTESTED,
    TPL_WORKS,
    Backlink,
    Base,
    InstantAttempt,
    LinkTemplate,
    TargetSite,
)
from app.instant import browser, runner


@pytest.fixture()
def session():
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    s = sessionmaker(bind=eng, expire_on_commit=False)()
    yield s
    s.close()


def _sites(session, n):
    out = []
    for i in range(n):
        s = TargetSite(url=f"https://site{i}.com/", domain=f"site{i}.com", title=f"Site {i}", daily_limit=10)
        session.add(s)
        out.append(s)
    session.flush()
    return out


def _js_page(domain):
    """What the browser sees once the page's scripts ran."""
    return f'<div id="report"><a href="https://{domain}/">{domain}</a></div>'


@respx.mock
def test_mark_hands_a_nolink_template_to_the_browser_lane_and_it_links(session):
    sites = _sites(session, 3)
    tpl = LinkTemplate(template="https://js.example/?url={{DOMAIN}}", host="js.example",
                       status=TPL_NOLINK, tries=2)
    session.add(tpl)
    session.flush()
    # the plain lane saw only the page shell on two sites
    for s in sites[:2]:
        session.add(InstantAttempt(template_id=tpl.id, target_site_id=s.id, page_url="x", status=IA_NOLINK))
    session.commit()
    respx.get(url__regex=r".*/robots\.txt").mock(return_value=httpx.Response(404))

    assert browser.mark(session, [tpl.id]) == 1
    assert tpl.needs_browser and tpl.status == TPL_UNTESTED and tpl.tries == 0
    assert session.execute(select(InstantAttempt)).first() is None   # old shell verdicts dropped

    seen = []

    async def render(url, domain=None):
        seen.append(url)
        domain = url.split("url=")[1]
        return 200, url, _js_page(domain)

    out = browser.run(session, workers=2, delay=0, render=render, sites_per_batch=1)
    assert out["linked"] == 3
    assert tpl.status == TPL_WORKS and tpl.links == 3
    links = list(session.execute(select(Backlink)).scalars())
    assert {l.target_domain for l in links} == {"site0.com", "site1.com", "site2.com"}
    assert all(l.status == "live" for l in links)

    # every pair is done: a second run loads nothing
    seen.clear()
    assert browser.run(session, delay=0, render=render)["attempted"] == 0 and not seen


@respx.mock
def test_plain_lane_and_verify_leave_browser_templates_alone(session):
    site = _sites(session, 1)[0]
    tpl = LinkTemplate(template="https://js.example/?url={{DOMAIN}}", host="js.example")
    session.add(tpl)
    session.commit()
    respx.get(url__regex=r".*/robots\.txt").mock(return_value=httpx.Response(404))
    browser.mark(session, [tpl.id])
    session.commit()

    async def render(url, domain=None):
        return 200, url, _js_page("site0.com")

    assert browser.run(session, delay=0, render=render)["linked"] == 1

    # the plain lane would only see the empty shell: it must not try the page
    shell = respx.get("https://js.example/?url=site0.com").mock(
        return_value=httpx.Response(200, text="<div id='report'></div>"))
    assert runner._queue(session, site, None) == []
    # ...and verify must not call the JavaScript link missing
    out = runner.verify(session)
    assert out["checked"] == 0 and not shell.called
    assert session.execute(select(Backlink)).scalar_one().status == "live"


@respx.mock
def test_an_untested_browser_template_that_never_links_is_retired(session):
    _sites(session, 4)
    tpl = LinkTemplate(template="https://shell.example/{{DOMAIN}}", host="shell.example")
    session.add(tpl)
    session.commit()
    respx.get(url__regex=r".*/robots\.txt").mock(return_value=httpx.Response(404))
    browser.mark(session, [tpl.id])

    calls = []

    async def render(url, domain=None):
        calls.append(url)
        return 200, url, "<p>rendered, but no link</p>"

    out = browser.run(session, delay=0, render=render, learn_after=2)
    assert len(calls) == 2                      # tried on two sites only
    assert tpl.status == TPL_NOLINK and out.get("linked", 0) == 0


@respx.mock
def test_a_failing_host_is_left_for_a_later_run(session):
    _sites(session, 6)
    tpl = LinkTemplate(template="https://slow.example/{{DOMAIN}}", host="slow.example",
                       status=TPL_WORKS, links=5, needs_browser=True)
    session.add(tpl)
    session.commit()
    respx.get(url__regex=r".*/robots\.txt").mock(return_value=httpx.Response(404))
    calls = []

    async def render(url, domain=None):
        calls.append(url)
        raise TimeoutError("Timeout 30000ms exceeded")

    out = browser.run(session, delay=0, render=render)
    assert len(calls) == runner.HOST_SLOW_AFTER     # then the host waits for the next run
    assert out["retry_later"] == 6 and out["attempted"] == 0
    assert tpl.status == TPL_WORKS


def test_link_selector_only_matches_links_to_the_site():
    sel = browser._link_selector("example.com")
    assert 'a[href^="https://example.com"]' in sel and 'a[href^="http://www.example.com"]' in sel
    assert sel.count("a[href^=") == 4
