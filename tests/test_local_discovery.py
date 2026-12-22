"""Registering your new live sites from a local folder of site builds."""
from __future__ import annotations

import httpx
import pytest
import respx
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db.models import Base, TargetSite
from app.sites import local_discovery as ld


@pytest.fixture()
def session():
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    s = sessionmaker(bind=eng, expire_on_commit=False)()
    yield s
    s.close()


@pytest.fixture(autouse=True)
def _default_directory_rule(monkeypatch):
    # the tests pin the default; the laptop's .env may say DISCOVER_DIRECTORIES=all
    from app.config import settings
    monkeypatch.setattr(settings, "discover_directories", "first")


def _page(title, desc="A daily gummy for energy, stamina and everyday vitality support."):
    return (f"<html><head><title>{title}</title>"
            f'<meta name="description" content="{desc}"></head><body>hi</body></html>')


def _build(root, batch, domain, title):
    d = root / batch / domain
    d.mkdir(parents=True)
    (d / "index.html").write_text(_page(title), encoding="utf-8")


def _known(session, domain, title, keywords, directories=False):
    session.add(TargetSite(url=f"https://{domain}/", domain=domain, title=title, keywords=keywords,
                           category="Health", description_short="Known product.", directories=directories))
    session.commit()


def _client():
    return httpx.Client(follow_redirects=True)


@respx.mock
def test_a_live_build_whose_title_matches_its_folder_is_registered(session, tmp_path):
    _build(tmp_path, "01-12-2026", "newsoda.com", "SodaNova | Men's Energy Gummies")
    respx.get("https://newsoda.com/").mock(
        return_value=httpx.Response(200, text=_page("SodaNova | Men's Energy Gummies")))

    rep = ld.discover(session, str(tmp_path), client=_client())
    site = session.scalars(select(TargetSite)).one()
    assert rep["added"] == ["newsoda.com"]
    assert (site.title, site.email, site.directories) == ("SodaNova", "info@newsoda.com", True)
    assert site.description_long.startswith("A daily gummy")
    assert rep["new_products"] == ["SodaNova"]


@respx.mock
def test_a_domain_now_showing_someone_elses_page_is_not_taken(session, tmp_path):
    _build(tmp_path, "b1", "expired.com", "SodaNova | Men's Energy Gummies")
    respx.get("https://expired.com/").mock(
        return_value=httpx.Response(200, text=_page("Cheap Shoes Online | Free Delivery")))

    rep = ld.discover(session, str(tmp_path), client=_client())
    assert rep["added"] == []
    assert rep["stats"]["live title differs from the local index.html"] == 1
    assert session.scalars(select(TargetSite)).all() == []


@respx.mock
def test_redirects_and_dead_domains_are_skipped(session, tmp_path):
    _build(tmp_path, "b1", "moved.com", "SodaNova")
    _build(tmp_path, "b1", "gone.com", "SodaNova")
    respx.get("https://moved.com/").mock(
        return_value=httpx.Response(301, headers={"Location": "https://other.com/"}))
    respx.get("https://other.com/").mock(return_value=httpx.Response(200, text=_page("SodaNova")))
    respx.get("https://gone.com/").mock(side_effect=httpx.ConnectError("no dns"))

    rep = ld.discover(session, str(tmp_path), client=_client())
    assert rep["added"] == []
    assert rep["stats"]["redirects elsewhere"] == 1
    assert rep["stats"]["unreachable"] == 1


@respx.mock
def test_a_listed_domain_needs_the_title_of_a_product_you_have(session, tmp_path):
    _known(session, "sodapeak-one.com", "SodaPeak", "sodapeak, sodapeak official website, sodapeak",
           directories=True)
    lst = tmp_path / "domains.txt"
    lst.write_text("sodapeak-two.com\nvendor-thing.com\n", encoding="utf-8")
    respx.get("https://sodapeak-two.com/").mock(
        return_value=httpx.Response(200, text=_page("SodaPeak(R) Official | Men's Gummies")))
    respx.get("https://vendor-thing.com/").mock(
        return_value=httpx.Response(200, text=_page("Some Other Shop")))

    rep = ld.discover(session, None, [str(lst)], client=_client())
    assert rep["added"] == ["sodapeak-two.com"]
    new = session.scalars(select(TargetSite).where(TargetSite.domain == "sodapeak-two.com")).one()
    assert new.title == "SodaPeak"                     # the name your other sites use
    assert new.keywords == "sodapeak, sodapeak official website, sodapeak"
    assert new.directories is False                    # the product already has its directory site


def test_affiliate_lists_are_never_read(tmp_path):
    (tmp_path / "product-affiliate-links.csv").write_text("vendor.com\n", encoding="utf-8")
    (tmp_path / "live-domains.csv").write_text("mine.com\n", encoding="utf-8")
    assert ld.listed_domains([str(tmp_path / "*.csv")]) == {"mine.com"}


@respx.mock
def test_registered_domains_are_not_fetched_again(session, tmp_path):
    _known(session, "already.com", "SodaNova", "sodanova")
    _build(tmp_path, "b1", "already.com", "SodaNova")
    route = respx.get("https://already.com/").mock(return_value=httpx.Response(200, text=_page("SodaNova")))

    rep = ld.discover(session, str(tmp_path), client=_client())
    assert rep["stats"]["candidates"] == 0
    assert route.call_count == 0


@respx.mock
def test_only_the_first_site_of_a_new_product_gets_directory_forms(session, tmp_path):
    for d in ("brandnew-a.com", "brandnew-b.com"):
        _build(tmp_path, "b1", d, "BrandNew | Joint Support")
        respx.get(f"https://{d}/").mock(return_value=httpx.Response(200, text=_page("BrandNew | Joint Support")))

    ld.discover(session, str(tmp_path), client=_client())
    flags = sorted(s.directories for s in session.scalars(select(TargetSite)))
    assert flags == [False, True]


@respx.mock
def test_dry_run_registers_nothing(session, tmp_path):
    _build(tmp_path, "b1", "newsoda.com", "SodaNova")
    respx.get("https://newsoda.com/").mock(return_value=httpx.Response(200, text=_page("SodaNova")))

    rep = ld.discover(session, str(tmp_path), client=_client(), dry_run=True)
    assert rep["added"] == ["newsoda.com"]
    assert session.scalars(select(TargetSite)).all() == []


@pytest.mark.parametrize("title, product", [
    ("Zeneara\u00ae | Ear Health Support", "Zeneara"),
    ("VapoCept\u00ae - OFFICIAL WEBSITE", "VapoCept"),
    ("SodaPeak #1 Official Website: Capsule Label", "SodaPeak"),
    ("Thermo Burn Pro", "Thermo Burn Pro"),
])
def test_product_name_from_a_page_title(title, product):
    assert ld.product_from_title(title) == product


@respx.mock
def test_a_hosting_placeholder_is_never_a_product(session, tmp_path):
    # an old site of yours that now shows the host's default page
    _known(session, "old.com", "P\u00e1gina padr\u00e3o", "x")
    _known(session, "gone.com", "Domain Suspended", "x")
    lst = tmp_path / "domains.txt"
    lst.write_text("other-default.com\nother-suspended.com\n", encoding="utf-8")
    respx.get("https://other-default.com/").mock(
        return_value=httpx.Response(200, text=_page("P\u00e1gina padr\u00e3o")))
    respx.get("https://other-suspended.com/").mock(
        return_value=httpx.Response(200, text=_page("Domain Suspended")))

    rep = ld.discover(session, None, [str(lst)], client=_client())
    assert rep["added"] == []
    assert rep["stats"]["hosting placeholder page"] == 2


@respx.mock
def test_discover_directories_all_gives_every_new_site_directory_forms(session, tmp_path, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "discover_directories", "all")
    for d in ("brandnew-a.com", "brandnew-b.com"):
        _build(tmp_path, "b1", d, "BrandNew | Joint Support")
        respx.get(f"https://{d}/").mock(return_value=httpx.Response(200, text=_page("BrandNew | Joint Support")))

    ld.discover(session, str(tmp_path), client=_client())
    assert [s.directories for s in session.scalars(select(TargetSite))] == [True, True]
