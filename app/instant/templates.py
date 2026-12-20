"""Link templates: public URL patterns that build a page for any domain.

A template looks like ``https://example-stats.com/www/{{DOMAIN}}``. Public lists
of them exist (see ``config/instant_sources.yaml``), but most entries in those
lists are not backlinks at all: open redirects (``/out.php?url=``) and search
result pages (``?q=``) only bounce the visitor, they never hold a link. Those
are dropped here, before a single request is made; whatever survives is then
proven or disproven by actually loading the page (see ``runner.py``).
"""
from __future__ import annotations

import re
from urllib.parse import quote, urlsplit

from app.processors.url_cleaner import host_of, root_domain

PLACEHOLDER = re.compile(r"\$?\{\{([A-Z_]+)\}\}")
KNOWN = {
    "DOMAIN", "NOPROTOCOL_URL", "URL", "ENCODE_URL", "ENCODE_NOPROTOCOL_URL",
    "ENCODE_DOMAIN", "ENCODE_HOST", "SECOND_LEVEL_DOMAIN", "HOST",
}

# Anything before the placeholder that says "I only redirect"
REDIRECT_HINTS = re.compile(
    r"(redirect|redir|goto|go\.php|out\.php|/out/|/go/|dest=|link=|exit|click|jump|away|"
    r"forward|interceptor|r\.php|url\.php|[?&]u=|[?&]to=|target=|ref=|track|[?&]sa=|"
    r"/url\?|leave|outgoing|external)",
    re.I,
)
# Search result pages are not stored pages; they hold nothing for us
SEARCH_HINTS = re.compile(r"(search|[?&](q|p|query|s|k|text|wd)=)", re.I)
SEARCH_ENGINES = (
    "google.", "bing.com", "yahoo.", "yandex.", "baidu.", "duckduckgo.", "ask.com",
    "aol.", "naver.", "seznam.", "sogou.", "so.com", "zapmeta.",
)


def normalise(template: str) -> str:
    """``${{DOMAIN}}`` (a common typo in public lists) becomes ``{{DOMAIN}}``."""
    return PLACEHOLDER.sub(lambda m: "{{" + m.group(1) + "}}", (template or "").strip())


def template_host(template: str) -> str:
    probe = PLACEHOLDER.sub("example", template)
    return (urlsplit(probe).hostname or "").lower()


def reject_reason(template: str) -> str | None:
    """Why a template can never yield a real backlink, or None if it might."""
    t = normalise(template)
    if not t.lower().startswith(("http://", "https://")):
        return "not http"
    names = PLACEHOLDER.findall(t)
    if not names:
        return "no placeholder"
    if any(n not in KNOWN for n in names):
        return "unknown placeholder"
    # a placeholder inside the host (``{{DOMAIN}}.stats.com``) is fine
    host = template_host(t)
    if not host:
        return "no host"
    if any(se in host for se in SEARCH_ENGINES):
        return "search engine"
    before = t[: t.find("{{")]
    if REDIRECT_HINTS.search(before):
        return "redirect"
    if SEARCH_HINTS.search(before):
        return "search page"
    return None


def expand(template: str, site_url: str) -> str:
    """Fill every placeholder for one of your sites."""
    parts = urlsplit(site_url if "://" in site_url else f"https://{site_url}")
    host = (parts.hostname or "").lower()
    domain = host[4:] if host.startswith("www.") else host
    noproto = (host + parts.path).rstrip("/")
    full = f"{parts.scheme or 'https'}://{noproto}"
    values = {
        "DOMAIN": domain,
        "HOST": host,
        "NOPROTOCOL_URL": noproto,
        "URL": full,
        "ENCODE_URL": quote(full, safe=""),
        "ENCODE_NOPROTOCOL_URL": quote(noproto, safe=""),
        "ENCODE_DOMAIN": quote(domain, safe=""),
        "ENCODE_HOST": quote(host, safe=""),
        "SECOND_LEVEL_DOMAIN": domain.split(".")[0],
    }
    return PLACEHOLDER.sub(lambda m: values.get(m.group(1), m.group(0)), normalise(template))


def site_root(url: str) -> str:
    """The name a site is known by: its host without ``www.``.

    For ``geelagen.com`` that is the registrable domain, as before; for a
    site on a shared domain (``arthryon.equalifieds.com``) it is the
    subdomain, so a link to the hub or to a sister site does not count.
    """
    host = host_of(url)
    return host[4:] if host.startswith("www.") else host


def links_to_site(host: str, site_key: str) -> bool:
    """Is ``host`` the site itself or one of its subdomains?"""
    host = (host or "").lower()
    return bool(host) and (host == site_key or host.endswith("." + site_key))
