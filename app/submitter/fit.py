"""Is this form really a place to list a website, and does our site belong there?

The form detector is generous on purpose: anything with a URL box scores. That
also catches newsletter boxes, account sign-ups, blog comment forms, URL
scanners, and niche directories (AI tools, SaaS, games) where a health site is
off-topic. Sending a listing to any of those is spam at best, and no backlink
comes of it. This module is the last gate before a form is filled.

Every rule here is about the page, not about which of your sites is being
submitted, so a rejection is recorded as ``no_form`` and the page is skipped for
all your sites.
"""
from __future__ import annotations

import re

from selectolax.parser import HTMLParser

from app.config import settings
from app.submitter.field_map import classify_field

LISTING_KEYS = {"title", "description_long", "description_short", "email", "owner_name", "keywords", "category"}

NOT_A_LISTING = re.compile(
    r"(sign-?up|register|/auth\b|log-?in|newsletter|subscribe|/join\b|/scan\b|/api/|download|"
    r"archive\.(li|is|ph|today)|contact|wp-comments-post|comment)",
    re.I,
)
COMMENT_FIELDS = re.compile(r"\b(comment|author|reply)\b", re.I)

# a listing page that says it is a general directory or search engine
GENERAL_DIRECTORY = re.compile(
    r"(web ?directory|link directory|site directory|business directory|directory submission|"
    r"submit (your )?(site|website|url|link)|add (your )?(site|website|url|link)|add url|addurl|"
    r"submit_url|submit\.php|search engine)",
    re.I,
)
DEFAULT_OFFTOPIC = (
    r"(\bai\b|\bai[- ]|aitool|\.ai\b|gpt|llm|mcp|saas|dev ?tools?|startup|launch|indie ?hack|"
    r"\bgames?\b|puzzle|css|design gallery|crypto|nft|web3|prompt|agents?\b|open ?source|"
    r"\bapps?\b|extension|plugin|theme)"
)


def _title(html: str) -> str:
    node = HTMLParser(html or "").css_first("title")
    return node.text(strip=True) if node else ""


def rejection(form, payload: dict, html: str, page_url: str) -> str | None:
    """Why this form must not receive a listing, or None when it may."""
    field_names = [n for n, m in form.field_meta.items() if m.get("type") != "hidden"]
    keys = {classify_field(n, form.field_meta.get(n, {})) for n in field_names}

    if NOT_A_LISTING.search(page_url) or NOT_A_LISTING.search(form.action or ""):
        return "not a listing form (sign-up, newsletter, comment, scanner or contact)"
    if COMMENT_FIELDS.search(" ".join(field_names)):
        return "blog comment form - posting a listing here would be comment spam"
    if "url" not in keys or len(keys & LISTING_KEYS) < 2:
        return "not a listing form (needs a URL field plus title/description/email)"

    title = _title(html)
    blob = f"{page_url} {title}"
    offtopic = re.compile(settings.submitter_offtopic or DEFAULT_OFFTOPIC, re.I)
    if offtopic.search(blob):
        return f"off-topic niche directory for this site: {title[:80]!r}"
    if settings.submitter_require_general and not GENERAL_DIRECTORY.search(f"{blob} {html[:20000]}"):
        return f"not a general web directory: {title[:80]!r}"
    return None
