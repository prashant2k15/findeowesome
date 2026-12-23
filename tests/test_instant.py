"""Instant backlinks: template filtering, expansion, link proof, learning."""
from __future__ import annotations

import httpx
import pytest
import respx
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db.models import (
    IA_LINKED,
    IA_NOLINK,
    IA_REDIRECT,
    TPL_NOLINK,
    TPL_WORKS,
    Backlink,
    Base,
    InstantAttempt,
    LinkTemplate,
    TargetSite,
)
from app.instant import runner
from app.instant.templates import expand, normalise, reject_reason


@pytest.fixture()
def session():
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    s = sessionmaker(bind=eng, expire_on_commit=False)()
    yield s
    s.close()


def _site(session, url="https://mine.com/", domain="mine.com"):
    s = TargetSite(url=url, domain=domain, title="Mine", daily_limit=10)
    session.add(s)
    session.flush()
    return s


# --- templates -------------------------------------------------------------
@pytest.mark.parametrize("tpl,reason", [
    ("https://stats.example/www/{{DOMAIN}}", None),
    ("https://{{DOMAIN}}.clearstats.example/", None),
    ("https://site.example/report?domain={{DOMAIN}}", None),
    ("https://x.example/out.php?url={{ENCODE_URL}}", "redirect"),
    ("https://x.example/redirect?to={{URL}}", "redirect"),
    ("https://images.google.sc/url?sa=t&url={{ENCODE_URL}}", "search engine"),
    ("https://find.example/search?q={{DOMAIN}}", "search page"),
    ("https://x.example/static/page", "no placeholder"),
    ("https://x.example/{{WHAT}}", "unknown placeholder"),
])
def test_reject_reason(tpl, reason):
    assert reject_reason(tpl) == reason


def test_typo_placeholder_is_normalised():
    assert normalise("http://a.example/www.${{NOPROTOCOL_URL}}/x") == "http://a.example/www.{{NOPROTOCOL_URL}}/x"


def test_expand_fills_every_placeholder():
    url = "https://www.mine.com/"
    assert expand("https://s.example/www/{{DOMAIN}}", url) == "https://s.example/www/mine.com"
    assert expand("https://s.example/?u={{ENCODE_URL}}", url) == "https://s.example/?u=https%3A%2F%2Fwww.mine.com"
    assert expand("https://s.example/{{NOPROTOCOL_URL}}", url) == "https://s.example/www.mine.com"
    assert expand("https://{{SECOND_LEVEL_DOMAIN}}.s.example/", url) == "https://mine.s.example/"


def test_load_source_accepts_json_and_text():
    assert runner.load_source('["https://a.example/{{DOMAIN}}"]') == ["https://a.example/{{DOMAIN}}"]
    assert runner.load_source('{"t": ["https://a.example/{{DOMAIN}}"]}') == ["https://a.example/{{DOMAIN}}"]
    assert runner.load_source("# c\nhttps://a.example/{{DOMAIN}}\n\n") == ["https://a.example/{{DOMAIN}}"]


def test_load_source_reads_the_other_public_formats():
    js = "urls.push(\n" + "".join(f"'http://s{i}.example/' + domain,\n" for i in range(5)) + \
        "'http://q.example/?d=' + domain + '&x=1');"
    out = runner.load_source(js)
    assert out[0] == "http://s0.example/{{DOMAIN}}" and "http://q.example/?d={{DOMAIN}}&x=1" in out
    tsv = "#\tPages\tStatus\n1\thttp://a.example/site/mine.org\tSuccess\n2\thttp://b.example/mine.org/\tSuccess"
    assert runner.load_source(tsv, "mine.org") == ["http://a.example/site/{{DOMAIN}}", "http://b.example/{{DOMAIN}}/"]
    braces = "http://a.example/{host}\nhttp://b.example/{url}.html\nhttp://c.example/{{DOMAIN}}"
    assert runner.load_source(braces) == [
        "http://a.example/{{DOMAIN}}", "http://b.example/{{DOMAIN}}.html", "http://c.example/{{DOMAIN}}"]


# --- link proof --------------------------------------------------------------
def test_find_site_link_prefers_dofollow():
    html = """<a href="https://mine.com/" rel="nofollow">Mine</a>
              <a href="http://www.mine.com/faq">Mine FAQ</a>
              <a href="https://other.com/">x</a>"""
    found = runner.find_site_link(html, "https://s.example/www/mine.com", "mine.com")
    assert found["href"] == "http://www.mine.com/faq"
    assert found["dofollow"] is True


def test_a_site_on_a_shared_domain_is_its_own_site():
    from app.instant.templates import site_root
    assert site_root("https://www.geelagen.com/") == "geelagen.com"
    assert site_root("https://arthryon.equalifieds.com/") == "arthryon.equalifieds.com"
    hub = '<a href="https://equalifieds.com/">hub</a><a href="https://jellyglow.equalifieds.com/">sister</a>'
    assert runner.find_site_link(hub, "https://r.example/x", "arthryon.equalifieds.com") is None
    mine = hub + '<a href="https://arthryon.equalifieds.com/order">me</a>'
    assert runner.find_site_link(mine, "https://r.example/x", "arthryon.equalifieds.com")["href"].endswith("/order")
    # a root-domain site still counts its own subdomains, as before
    assert runner.find_site_link('<a href="https://shop.mine.com/">s</a>', "https://r.example/", "mine.com")


def test_find_site_link_none_when_only_text():
    assert runner.find_site_link("<p>mine.com is a site</p>", "https://s.example/", "mine.com") is None


@respx.mock
def test_check_page_rejects_a_redirect_to_the_site():
    respx.get("https://s.example/go/mine.com").mock(
        return_value=httpx.Response(302, headers={"Location": "https://mine.com/"}))
    respx.get("https://mine.com/").mock(return_value=httpx.Response(200, text='<a href="https://mine.com/">x</a>'))
    with httpx.Client(follow_redirects=True) as c:
        res = runner.check_page(c, "https://s.example/go/mine.com", "mine.com")
    assert res.status == IA_REDIRECT


# --- the run -----------------------------------------------------------------
@respx.mock
def test_run_keeps_only_pages_that_link_and_learns(session):
    a = _site(session)
    b = _site(session, "https://second.com/", "second.com")
    session.add_all([
        LinkTemplate(template="https://good.example/www/{{DOMAIN}}", host="good.example"),
        LinkTemplate(template="https://empty.example/www/{{DOMAIN}}", host="empty.example"),
    ])
    session.commit()

    for d in ("mine.com", "second.com"):
        respx.get(f"https://good.example/www/{d}").mock(
            return_value=httpx.Response(200, text=f'<a href="https://{d}/">{d}</a>'))
        respx.get(f"https://empty.example/www/{d}").mock(
            return_value=httpx.Response(200, text="<p>nothing here</p>"))
    respx.get(url__regex=r".*/robots\.txt").mock(return_value=httpx.Response(404))

    summary = runner.run(session, workers=2, learn_after=2)
    session.commit()

    assert summary["linked"] == 2
    links = list(session.execute(select(Backlink)).scalars())
    assert {l.target_domain for l in links} == {"mine.com", "second.com"}
    assert all(l.status == "live" and l.is_dofollow for l in links)

    tpls = {t.host: t for t in session.execute(select(LinkTemplate)).scalars()}
    assert tpls["good.example"].status == TPL_WORKS
    assert tpls["empty.example"].status == TPL_NOLINK       # retired after 2 sites

    statuses = sorted(x.status for x in session.execute(select(InstantAttempt)).scalars())
    assert statuses == [IA_LINKED, IA_LINKED, IA_NOLINK, IA_NOLINK]

    # second run: every pair is done, nothing is requested again
    again = runner.run(session, workers=2)
    assert again["attempted"] == 0


@respx.mock
def test_dead_host_is_retired_after_one_site(session):
    _site(session)
    _site(session, "https://second.com/", "second.com")
    session.add(LinkTemplate(template="https://gone.example/www/{{DOMAIN}}", host="gone.example"))
    session.commit()
    respx.get(url__regex=r".*/robots\.txt").mock(return_value=httpx.Response(404))
    route = respx.get(url__regex=r"https://gone\.example/www/.*").mock(return_value=httpx.Response(404))

    runner.run(session, workers=1)
    session.commit()
    assert route.call_count == 1          # the second site never paid for it
    tpl = session.execute(select(LinkTemplate)).scalar_one()
    assert tpl.status == "dead"


@respx.mock
def test_batch_of_sites_shares_one_pool(session):
    for i in range(5):
        _site(session, f"https://s{i}.com/", f"s{i}.com")
    session.add(LinkTemplate(template="https://good.example/www/{{DOMAIN}}", host="good.example",
                             status=TPL_WORKS, links=1))
    session.commit()
    respx.get(url__regex=r".*/robots\.txt").mock(return_value=httpx.Response(404))
    for i in range(5):
        respx.get(f"https://good.example/www/s{i}.com").mock(
            return_value=httpx.Response(200, text=f'<a href="https://s{i}.com/">s{i}</a>'))

    summary = runner.run(session, workers=4, sites_per_batch=3)
    session.commit()
    assert summary["linked"] == 5
    projects = {l.project for l in session.execute(select(Backlink)).scalars()}
    assert projects == {f"instant:s{i}.com" for i in range(5)}


@respx.mock
def test_working_template_error_is_retried_later(session):
    _site(session)
    session.add(LinkTemplate(template="https://good.example/www/{{DOMAIN}}", host="good.example",
                             status=TPL_WORKS, links=3))
    session.commit()
    respx.get(url__regex=r".*/robots\.txt").mock(return_value=httpx.Response(404))
    route = respx.get("https://good.example/www/mine.com")
    route.mock(return_value=httpx.Response(503))

    first = runner.run(session, workers=1)
    session.commit()
    assert first.get("retry_later") == 1
    assert session.execute(select(InstantAttempt)).first() is None

    route.mock(return_value=httpx.Response(200, text='<a href="https://mine.com/">m</a>'))
    second = runner.run(session, workers=1)
    assert second["linked"] == 1


@respx.mock
def test_a_failing_host_is_left_for_a_later_run(session):
    for i in range(6):
        _site(session, f"https://s{i}.com/", f"s{i}.com")
    session.add(LinkTemplate(template="https://busy.example/www/{{DOMAIN}}", host="busy.example",
                             status=TPL_WORKS, links=5))
    session.commit()
    respx.get(url__regex=r".*/robots\.txt").mock(return_value=httpx.Response(404))
    route = respx.get(url__regex=r"https://busy\.example/www/.*").mock(
        return_value=httpx.Response(503))

    summary = runner.run(session, workers=1, sites_per_batch=6)
    assert route.call_count == runner.HOST_SLOW_AFTER     # the rest never waited on it
    assert summary["retry_later"] == 6                    # nothing burnt
    assert session.execute(select(InstantAttempt)).first() is None


@respx.mock
def test_jobs_queued_behind_a_dead_host_do_not_each_time_out(session):
    for i in range(8):
        _site(session, f"https://s{i}.com/", f"s{i}.com")
    session.add(LinkTemplate(template="https://down.example/www/{{DOMAIN}}", host="down.example",
                             status=TPL_WORKS, links=5))
    session.commit()
    robots = respx.get("https://down.example/robots.txt").mock(
        side_effect=httpx.ConnectError("refused"))
    route = respx.get(url__regex=r"https://down\.example/www/.*").mock(
        side_effect=httpx.ConnectError("refused"))

    summary = runner.run(session, workers=8, sites_per_batch=8)
    assert robots.call_count == 1                         # fetched once, not per thread
    assert route.call_count == runner.HOST_DOWN_AFTER
    assert summary["retry_later"] == 8


@respx.mock
def test_one_link_per_report_site(session):
    _site(session)
    session.add_all([
        LinkTemplate(template="https://rep.example/a/{{DOMAIN}}", host="rep.example", status=TPL_WORKS, links=9),
        LinkTemplate(template="https://rep.example/b/{{DOMAIN}}", host="rep.example", status=TPL_WORKS, links=5),
    ])
    session.commit()
    respx.get(url__regex=r".*/robots\.txt").mock(return_value=httpx.Response(404))
    route = respx.get(url__regex=r"https://rep\.example/[ab]/mine\.com").mock(
        return_value=httpx.Response(200, text='<a href="https://mine.com/">m</a>'))

    summary = runner.run(session, workers=2)
    assert route.call_count == 1 and summary["linked"] == 1
    # and a later run does not ask for the other spelling either
    assert runner.run(session, workers=2)["attempted"] == 0
    assert route.call_count == 1


@respx.mock
def test_an_unproven_template_is_tried_on_two_sites_per_batch(session):
    for i in range(6):
        _site(session, f"https://s{i}.com/", f"s{i}.com")
    session.add(LinkTemplate(template="https://new.example/www/{{DOMAIN}}", host="new.example"))
    session.commit()
    respx.get(url__regex=r".*/robots\.txt").mock(return_value=httpx.Response(404))
    route = respx.get(url__regex=r"https://new\.example/www/.*").mock(
        return_value=httpx.Response(200, text="<p>nothing</p>"))

    runner.run(session, workers=4, sites_per_batch=6, learn_after=2)
    assert route.call_count == 2
    assert session.execute(select(LinkTemplate)).scalar_one().status == TPL_NOLINK


def test_timeouts_get_a_second_chance():
    assert not runner.is_permanent(runner.PageResult("error", detail="ReadTimeout: timed out"))
    assert runner.is_permanent(runner.PageResult("error", detail="ConnectError: [Errno 11001]"))
    assert runner.is_permanent(runner.PageResult("error", 404, detail="HTTP 404"))


def test_backlinks_report_lists_only_your_sites(session, tmp_path):
    import csv

    from app.exporters.backlinks_report import export
    from app.trackers.backlink_tracker import add_backlink

    _site(session)
    add_backlink(session, "https://s.example/www/mine.com", "https://mine.com/", project="instant:mine.com")
    add_backlink(session, "https://old.example/", "https://someone-else.com/", project="old test")
    session.commit()

    rep = export(session, tmp_path)
    rows = list(csv.DictReader(open(rep["report"], encoding="utf-8-sig")))
    assert [r["backlink_page"] for r in rows] == ["https://s.example/www/mine.com"]
    assert rows[0]["method"] == "instant page" and rows[0]["your_site"] == "mine.com"
    assert (tmp_path / "submission_attempts.csv").exists()


def test_backlinks_summary_has_one_line_per_site(session, tmp_path):
    import csv

    from app.exporters.backlinks_report import export
    from app.trackers.backlink_tracker import add_backlink

    _site(session)
    for page, dofollow in (("https://a.example/mine.com", True), ("https://b.example/mine.com", False)):
        b = add_backlink(session, page, "https://mine.com/", project="instant:mine.com")
        b.status, b.is_dofollow = "live", dofollow
    session.commit()

    rep = export(session, tmp_path)
    rows = list(csv.DictReader(open(rep["summary"], encoding="utf-8-sig")))
    assert rows == [{"your_site": "mine.com", "product": "Mine", "live_links": "2", "dofollow_live": "1",
                     "linking_domains": "2", "awaiting_approval": "0"}]


@respx.mock
def test_verify_marks_a_vanished_link_missing(session):
    site = _site(session)
    session.add(LinkTemplate(template="http://flaky.example/www/{{DOMAIN}}", host="flaky.example"))
    session.commit()
    respx.get(url__regex=r".*/robots\.txt").mock(return_value=httpx.Response(404))
    route = respx.get("http://flaky.example/www/mine.com")
    route.mock(return_value=httpx.Response(200, text='<a href="http://mine.com/">mine</a>'))
    runner.run(session, workers=1)
    session.commit()

    # same http:// page again (not the canonical https form), link now gone
    route.mock(return_value=httpx.Response(200, text="<p>gone</p>"))
    rep = runner.verify(session, workers=1)
    session.commit()
    link = session.execute(select(Backlink)).scalar_one()
    assert rep["lost"] == 1 and link.status == "missing" and link.lost_at is not None


def test_load_source_with_sample_domain_objects():
    text = '[{"url": "http://stats.example/h4link.duckdns.org"}, {"url": "http://w.example/?d=h4link.duckdns.org"}]'
    assert runner.load_source(text, "h4link.duckdns.org") == [
        "http://stats.example/{{DOMAIN}}", "http://w.example/?d={{DOMAIN}}"]


def test_sync_reads_a_list_kept_on_disk(session, tmp_path):
    (tmp_path / "extra.txt").write_text(
        "# hand-picked\nhttps://whois.example/?domain={{DOMAIN}}\nhttps://stats.example/www/{{DOMAIN}}\n",
        encoding="utf-8")
    out = runner.sync_templates(session, [{"file": str(tmp_path / "extra.txt")}],
                                client=httpx.Client())
    assert out["added"] == 2 and out["sources_failed"] == 0
    rows = session.execute(select(LinkTemplate.template, LinkTemplate.source)).all()
    assert {r[0] for r in rows} == {"https://whois.example/?domain={{DOMAIN}}",
                                    "https://stats.example/www/{{DOMAIN}}"}
    assert {r[1] for r in rows} == {"file:" + str(tmp_path / "extra.txt")}


# --- slow lane (2026-12-22: ~25k pairs sat in retry_later behind busy hosts) --
@respx.mock
def test_slow_lane_pauses_a_refusing_host_and_tries_it_again(session):
    for i in range(6):
        _site(session, f"https://s{i}.com/", f"s{i}.com")
    session.add(LinkTemplate(template="https://busy.example/www/{{DOMAIN}}", host="busy.example",
                             status=TPL_WORKS, links=5))
    session.commit()
    respx.get(url__regex=r".*/robots\.txt").mock(return_value=httpx.Response(404))
    calls = {"n": 0}

    def answer(request):
        calls["n"] += 1      # refuses the first 3 pages, then is fine again
        if calls["n"] <= runner.HOST_SLOW_AFTER:
            return httpx.Response(429)
        return httpx.Response(200, text=f'<a href="https://{request.url.path.split("/")[-1]}/">x</a>')

    respx.get(url__regex=r"https://busy\.example/www/.*").mock(side_effect=answer)
    summary = runner.run(session, workers=4, sites_per_batch=6, proven_only=True,
                         delay=0, cooldown=0.01, max_cooldowns=1)
    assert summary["linked"] == 6 - runner.HOST_SLOW_AFTER   # pages after the pause linked
    assert summary["retry_later"] == runner.HOST_SLOW_AFTER  # the refused ones are not burnt


@respx.mock
def test_slow_lane_skips_untested_templates_and_stops_at_its_deadline(session):
    _site(session)
    session.add_all([
        LinkTemplate(template="https://new.example/www/{{DOMAIN}}", host="new.example"),
        LinkTemplate(template="https://good.example/www/{{DOMAIN}}", host="good.example",
                     status=TPL_WORKS, links=2),
    ])
    session.commit()
    respx.get(url__regex=r".*/robots\.txt").mock(return_value=httpx.Response(404))
    new = respx.get("https://new.example/www/mine.com").mock(return_value=httpx.Response(200))
    good = respx.get("https://good.example/www/mine.com").mock(return_value=httpx.Response(200))

    summary = runner.run(session, workers=2, proven_only=True, minutes=-1)
    assert new.call_count == 0 and good.call_count == 0
    assert summary["left_for_next_run"] == 1
    assert session.execute(select(InstantAttempt)).first() is None   # nothing recorded
