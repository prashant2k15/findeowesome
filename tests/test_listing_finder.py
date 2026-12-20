"""After a directory accepts a submission, find the published listing."""
from __future__ import annotations

import httpx
import respx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.models import Base
from app.trackers import listing_finder
from app.trackers.backlink_tracker import add_backlink

HOME = """<html><body><form action="/search.php" method="get">
<input type="text" name="search"><input type="hidden" name="type" value="links">
<input type="submit" value="Search"></form></body></html>"""


@respx.mock
def test_listing_is_found_through_the_directorys_own_search_form():
    respx.get("https://dir.example/").mock(return_value=httpx.Response(200, text=HOME))
    respx.get("https://dir.example/search.php", params={"search": "mine.com", "type": "links"}).mock(
        return_value=httpx.Response(200, text='<a href="https://mine.com/" rel="nofollow">Mine</a>'))
    with httpx.Client() as c:
        page, link = listing_finder.find_listing(c, "https://dir.example/submit.php", "mine.com")
    assert "search.php?search=mine.com" in page
    assert link["href"] == "https://mine.com/" and link["dofollow"] is False


@respx.mock
def test_an_echoed_query_is_not_a_listing():
    respx.get("https://dir.example/").mock(return_value=httpx.Response(200, text=HOME))
    respx.get(url__regex=r"https://dir\.example/.*").mock(
        return_value=httpx.Response(200, text="<p>No results for mine.com</p>"))
    with httpx.Client() as c:
        assert listing_finder.find_listing(c, "https://dir.example/submit.php", "mine.com") is None


@respx.mock
def test_check_submissions_moves_a_found_listing_to_live():
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    s = sessionmaker(bind=eng, expire_on_commit=False)()
    link = add_backlink(s, "https://dir.example/submit.php", "https://mine.com/", project="submission:mine.com")
    s.commit()
    respx.get("https://dir.example/").mock(return_value=httpx.Response(200, text=HOME))
    respx.get("https://dir.example/search.php", params={"search": "mine.com", "type": "links"}).mock(
        return_value=httpx.Response(200, text='<a href="https://mine.com/">Mine</a>'))

    rep = listing_finder.check_submissions(s)
    assert rep["found"] == 1
    assert link.status == "live" and "search.php" in link.source_url and link.is_dofollow


@respx.mock
def test_found_href_becomes_the_tracked_target_and_clashes_merge():
    from sqlalchemy import select

    from app.db.models import Backlink, Submission

    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    s = sessionmaker(bind=eng, expire_on_commit=False)()
    a = add_backlink(s, "https://dir.example/submit.php?c=1", "https://mine.com/", project="submission:mine.com")
    b = add_backlink(s, "https://dir.example/submit.php?c=2", "https://mine.com/", project="submission:mine.com")
    s.add_all([Submission(opportunity_id=1, target_site_id=1, submit_url="x", status="submitted", backlink_id=a.id),
               Submission(opportunity_id=2, target_site_id=1, submit_url="y", status="submitted", backlink_id=b.id)])
    s.commit()
    respx.get("https://dir.example/").mock(return_value=httpx.Response(200, text=HOME))
    respx.get("https://dir.example/search.php", params={"search": "mine.com", "type": "links"}).mock(
        return_value=httpx.Response(200, text='<a href="http://www.mine.com/about">Mine</a>'))

    listing_finder.check_submissions(s)
    s.commit()
    links = list(s.execute(select(Backlink)).scalars())
    assert len(links) == 1                                  # the duplicate merged away
    assert links[0].target_url == "https://mine.com/about" and links[0].status == "live"
    assert {x.backlink_id for x in s.execute(select(Submission)).scalars()} == {links[0].id}
