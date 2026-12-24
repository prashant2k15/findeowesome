import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.collectors.github_collector import _likely_list_file, _raw_url
from app.db.models import Base


@pytest.fixture()
def session():
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    s = sessionmaker(bind=eng, expire_on_commit=False)()
    yield s
    s.close()


def test_likely_list_file_accepts_backlink_data_files():
    assert _likely_list_file("data/backlink-sites.csv") is True
    assert _likely_list_file("lists/directories.txt") is True
    assert _likely_list_file("README.md") is True


def test_likely_list_file_rejects_irrelevant_or_large_files():
    assert _likely_list_file("src/application.py") is False
    assert _likely_list_file("image.png") is False
    assert _likely_list_file("lists/backlinks.csv", 2_000_001) is False


def test_raw_url_escapes_branch_and_path():
    url = _raw_url("owner/repo", "feature/test", "lists/my sites.csv")
    assert url == "https://raw.githubusercontent.com/owner/repo/feature/test/lists/my%20sites.csv"


def test_search_queries_adds_the_list_kept_on_disk(tmp_path):
    from app.collectors.github_collector import SEARCH_QUERIES, search_queries

    f = tmp_path / "q.txt"
    f.write_text("# comment\n\nedu backlinks\n%s\nweb directories list\n" % SEARCH_QUERIES[0], encoding="utf-8")
    got = search_queries(f)
    assert got[: len(SEARCH_QUERIES)] == SEARCH_QUERIES
    assert got[len(SEARCH_QUERIES):] == ["edu backlinks", "web directories list"]


def test_discover_skips_repos_already_registered(session, monkeypatch):
    import app.collectors.github_collector as gc
    from app.db.models import SeedSource

    session.add(SeedSource(url="https://raw.githubusercontent.com/old/repo/main/README.md",
                           label="github:old/repo:README.md", enabled=True))
    session.flush()

    class Resp:
        status_code = 200

        def __init__(self, items):
            self._items = items

        def raise_for_status(self):
            pass

        def json(self):
            return {"items": self._items}

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, params=None):
            return Resp([{"full_name": "old/repo", "default_branch": "main"},
                         {"full_name": "new/repo", "default_branch": "main"}])

    opened = []
    monkeypatch.setattr(gc, "_client", lambda: Client())
    monkeypatch.setattr(gc, "_candidate_files", lambda c, full, b: opened.append(full) or ["README.md"])
    monkeypatch.setattr(gc, "SEARCH_PAUSE", 0)

    added = gc.discover_lists(session, queries=["web directories list"])
    assert opened == ["new/repo"]          # searched by stars and by updated, opened once
    assert added == 1
