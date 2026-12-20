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
