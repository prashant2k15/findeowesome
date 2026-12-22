"""Register your new live sites from a local folder of site builds.

Reads ``<root>/<any folder>/<domain>/index.html`` (one folder per site, named
after its domain) and, optionally, domain lists in ``.xlsx`` / ``.csv`` /
``.txt`` files. A domain that is not registered yet is added only when its
live homepage answers 200 on that same domain and

  * its ``<title>`` is the title of the local ``index.html`` (the page you
    deployed is what is live there), or
  * it has no local folder, and its title names a product you already have
    (the title of one of your registered sites).

So an expired domain now parked by someone else, a redirect, or a vendor's
own site that only shows up in a list is never taken for yours.

The new site copies what your other sites of the same product use (title,
keywords, category). A brand-new product gets directory submissions on its
first site only, the "one site per product" rule; every other new site gets
instant links only.
"""
from __future__ import annotations

import collections
import csv
import glob
import html
import io
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import TargetSite
from app.instant.templates import site_root

log = logging.getLogger(__name__)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_META_DESC = (
    re.compile(r'<meta[^>]+name=["\']description["\'][^>]*content=["\']([^"\']+)', re.I),
    re.compile(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*name=["\']description["\']', re.I),
)
_FOLDER_NAME = re.compile(r"^(?:[a-z0-9-]+\.)+[a-z]{2,10}$")
_DOMAIN_IN_TEXT = re.compile(
    r"\b((?:[a-z0-9-]+\.)+(?:com|net|org|us|co|info|shop|store|online|site|xyz|io|life|health|pro))\b",
    re.I)
# lists that name other people's sites (affiliate / vendor pages) prove nothing
_FOREIGN_LIST = re.compile(r"affiliate|vendor|competitor", re.I)
_NEVER = ("gmail.com", "google.com", "bing.com", "github.com", "cloudflare.com", "fastcomet.com")
MIN_PRODUCT_CHARS = 5          # shorter titles ("Keto") match far too much
# what a host shows on a domain with no site: never a product, never yours
_PLACEHOLDER_TITLE = re.compile(
    r"p.gina padr|default (web )?page|index of /|welcome to nginx|apache2? .*(default|works)|"
    r"account (has been )?suspended|domain suspended|suspended (page|domain|account)|"
    r"domain (is )?for sale|buy this domain|parked|coming soon|under construction|"
    r"site not found|page not found|^40[0-9]\b|forbidden|web hosting|cpanel|plesk|"
    r"^(home|untitled|document|error)$", re.I)


def is_placeholder(title: str | None) -> bool:
    return not (title or "").strip() or bool(_PLACEHOLDER_TITLE.search(title or ""))


def norm(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _clean(text: str | None, limit: int = 300) -> str:
    text = re.sub(r"\s+", " ", html.unescape(text or "")).replace("\ufffd", "").strip()
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip(",;:-") + "."
    return text


def page_title(markup: str) -> str:
    m = _TITLE.search(markup or "")
    return _clean(m.group(1), 500) if m else ""


def meta_description(markup: str) -> str:
    for rx in _META_DESC:
        m = rx.search(markup or "")
        if m:
            return _clean(m.group(1))
    return ""


def product_from_title(title: str) -> str:
    """'Zeneara(R) | Ear Health Support' -> 'Zeneara'."""
    head = re.split(r"\s[|\-\u2013\u2014:\u00b7]\s|\s*[|\u2013\u2014\u00b7]\s*", title, maxsplit=1)[0]
    head = re.sub(r"[\u00ae\u2122\u00a9]", "", head)
    head = re.sub(r"\s*(#1\b|\(official site\)|\bofficial\b).*$", "", head, flags=re.I)
    return re.sub(r"\s+", " ", head).strip(" -|:")


# --- reading the local folder ---------------------------------------------
def local_folders(root: str) -> dict[str, set[str]]:
    """domain -> normalised titles of its local index.html (one per copy)."""
    found: dict[str, set[str]] = {}
    for path in glob.glob(os.path.join(root, "*", "*", "index.html")):
        name = os.path.basename(os.path.dirname(path)).lower().removeprefix("www.")
        if not _FOLDER_NAME.match(name):
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                title = page_title(fh.read(200_000))
        except OSError:
            continue
        if title:
            found.setdefault(name, set()).add(norm(title))
    return found


def _cells(path: str):
    low = path.lower()
    if low.endswith(".xlsx"):
        try:
            import openpyxl
        except ImportError:
            log.warning("openpyxl not installed; skipped %s", path)
            return
        wb = openpyxl.load_workbook(path, read_only=True)
        for ws in wb.worksheets:
            if ws.title.lower().startswith("not live"):
                continue
            for row in ws.iter_rows(values_only=True):
                for v in row:
                    if isinstance(v, str):
                        yield v
        return
    with open(path, encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    if low.endswith(".csv"):
        for row in csv.reader(io.StringIO(text)):
            yield from row
    else:
        yield text


def listed_domains(patterns: list[str]) -> set[str]:
    """Domains named in the list files matching the glob patterns."""
    out: set[str] = set()
    for pattern in patterns:
        for path in glob.glob(pattern):
            if _FOREIGN_LIST.search(os.path.basename(path)):
                continue
            for cell in _cells(path):
                out.update(m.lower().removeprefix("www.") for m in _DOMAIN_IN_TEXT.findall(cell))
    return out


# --- probing ----------------------------------------------------------------
@dataclass(slots=True)
class Probe:
    domain: str
    status: int | None
    final_host: str | None
    title: str = ""
    description: str = ""


def probe(client: httpx.Client, domain: str) -> Probe:
    try:
        r = client.get(f"https://{domain}/")
    except Exception:
        return Probe(domain, None, None)
    final = (r.url.host or "").lower().removeprefix("www.")
    return Probe(domain, r.status_code, final, page_title(r.text), meta_description(r.text))


# --- deciding ---------------------------------------------------------------
@dataclass(slots=True)
class Found:
    domain: str
    title: str          # product name used as the site title
    description: str
    how: str            # "folder" | "known product"


def decide(p: Probe, folders: dict[str, set[str]], products: list[str]) -> tuple[Found | None, str]:
    """(site to add, None) or (None, reason it is not taken)."""
    if p.status != 200:
        return None, f"http {p.status}" if p.status else "unreachable"
    if p.final_host != p.domain:
        return None, "redirects elsewhere"
    if is_placeholder(p.title):
        return None, "hosting placeholder page"
    nt = norm(p.title)
    known = next((t for t in products if norm(t) in nt), None)
    if p.domain in folders:
        if nt not in folders[p.domain]:
            return None, "live title differs from the local index.html"
        return Found(p.domain, known or product_from_title(p.title), p.description, "folder"), ""
    if not known:
        return None, "not a product of yours"
    return Found(p.domain, known, p.description, "known product"), ""


def _product_profiles(session: Session) -> tuple[list[str], dict[str, dict]]:
    """Product titles (longest first) and what their existing sites use."""
    by_norm: dict[str, list[TargetSite]] = collections.defaultdict(list)
    for site in session.scalars(select(TargetSite)):
        if len(norm(site.title)) >= MIN_PRODUCT_CHARS and not is_placeholder(site.title):
            by_norm[norm(site.title)].append(site)
    profiles, titles = {}, []
    for n, sites in by_norm.items():
        title = collections.Counter(s.title for s in sites).most_common(1)[0][0]
        titles.append(title)
        profiles[n] = {
            "title": title,
            "keywords": collections.Counter(s.keywords for s in sites if s.keywords).most_common(1)[0][0]
            if any(s.keywords for s in sites) else None,
            "category": next((s.category for s in sites if s.category), None),
            "description": next((s.description_short for s in sites if s.description_short), None),
            "country": next((s.country for s in sites if s.country), None),
            "has_directory_site": any(s.directories for s in sites),
        }
    return sorted(titles, key=lambda t: -len(norm(t))), profiles


def build_site(f: Found, profile: dict | None, directories: bool) -> TargetSite:
    title = profile["title"] if profile else f.title
    low = title.lower()
    desc = f.description if len(f.description) >= 40 else (
        (profile or {}).get("description")
        or f"{title} official website: product overview, ingredients, usage and guarantee details.")
    url = f"https://{f.domain}/"
    return TargetSite(
        url=url, domain=site_root(url), title=title,
        description_short=desc[:255], description_long=desc,
        keywords=(profile or {}).get("keywords") or f"{low}, {low} official website, {low.replace(' ', '')}",
        category=(profile or {}).get("category") or "Health",
        owner_name=f"{title} Team", email=f"info@{f.domain}",
        country=(profile or {}).get("country") or "United States",
        daily_limit=30, directories=directories, enabled=True,
    )


def discover(
    session: Session,
    root: str | None,
    list_patterns: list[str] | None = None,
    client: httpx.Client | None = None,
    workers: int = 16,
    dry_run: bool = False,
) -> dict:
    """Probe every unregistered domain found locally and register the live ones."""
    have = {d for (d,) in session.execute(select(TargetSite.domain))}
    folders = local_folders(root) if root else {}
    cands = set(folders) | listed_domains(list_patterns or [])
    cands = sorted(d for d in cands if d not in have and not d.endswith(_NEVER))
    titles, profiles = _product_profiles(session)

    own = client or httpx.Client(timeout=20, follow_redirects=True, headers={"User-Agent": UA})
    try:
        with ThreadPoolExecutor(max(1, workers)) as pool:
            probes = list(pool.map(lambda d: probe(own, d), cands))
    finally:
        if client is None:
            own.close()

    stats = collections.Counter(candidates=len(cands))
    added: list[str] = []
    directory_given: dict[str, str] = {}        # norm title -> product name
    for p in probes:
        found, why = decide(p, folders, titles)
        if not found:
            stats[why] += 1
            continue
        n = norm(found.title)
        profile = profiles.get(n)
        # directory forms: by default a product you have no site of yet, its
        # first site only; DISCOVER_DIRECTORIES=all gives every new site them
        # (user, 2026-12-22: "sare domain ka backlink banaw")
        directories = settings.discover_directories == "all" or (
            profile is None and n not in directory_given)
        if directories:
            directory_given[n] = found.title
        if not dry_run:
            session.add(build_site(found, profile, directories))
        added.append(found.domain)
        stats["added via " + found.how] += 1
    if not dry_run:
        session.flush()
    return {"added": added, "stats": dict(stats), "new_products": sorted(directory_given.values())}
