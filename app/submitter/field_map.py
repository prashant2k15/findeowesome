"""Map a remote form's fields onto your site data.

Every directory names its fields differently - `url`, `siteurl`, `web_site`,
`link_url`, `txtURL`. Matching is done on the field name, its label and its
placeholder, most specific pattern first, so `email` never swallows `emailtitle`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# (canonical key, regex matched against name/label/placeholder) - order matters
PATTERNS: list[tuple[str, str]] = [
    ("url", r"\b(site_?url|web_?site_?url|link_?url|homepage|domain_?name|your_?site|txt_?url)\b"),
    ("url", r"^(url|website|site|link|www)$"),
    ("url", r"(url|website|homepage)"),
    ("email", r"(e-?mail|owner_?mail|contact_?mail)"),
    ("title", r"(site_?title|site_?name|page_?title|web_?name|listing_?title)"),
    ("title", r"^(title|name|sitename)$"),
    ("description_long", r"(long_?desc|full_?desc|description|about|details|summary|body|content|comments?)"),
    ("description_short", r"(short_?desc|brief|tagline|excerpt|meta_?desc)"),
    ("keywords", r"(keyword|tags?|meta_?key)"),
    ("category", r"(categor|section|topic|niche|industry)"),
    ("owner_name", r"(your_?name|owner|contact_?name|full_?name|first_?name|admin_?name)"),
    ("owner_name", r"^(name|fname|username_?real)$"),
    ("company", r"(company|business_?name|organi[sz]ation|firm)"),
    ("phone", r"(phone|mobile|tel|contact_?number)"),
    ("city", r"(city|town|locality)"),
    ("country", r"(country|nation)"),
    ("username", r"(user_?name|user_?id|login|nick)"),
    ("password", r"(pass_?word|passwd|pwd)"),
]

# Fields we must never invent a value for
SKIP_PATTERNS = (
    r"captcha", r"csrf", r"token", r"nonce", r"honeypot", r"^hp_", r"_wpnonce",
    r"security", r"verify_?code", r"answer",
)

# A hidden text field with no label is often a honeypot: filling it flags a bot.
HONEYPOT_HINTS = ("website2", "url2", "email2", "leave_blank", "confirm_email_hp", "hp")


@dataclass(slots=True)
class SiteData:
    """Flattened view of a TargetSite, plus per-form derived values."""

    url: str
    title: str
    email: str | None = None
    description_short: str | None = None
    description_long: str | None = None
    keywords: str | None = None
    category: str | None = None
    owner_name: str | None = None
    company: str | None = None
    phone: str | None = None
    city: str | None = None
    country: str | None = None
    username: str | None = None
    password: str | None = None

    @classmethod
    def from_model(cls, site) -> "SiteData":
        return cls(
            url=site.url,
            title=site.title,
            email=site.email,
            description_short=site.description_short,
            description_long=site.description_long or site.description_short,
            keywords=site.keywords,
            category=site.category,
            owner_name=site.owner_name,
            company=site.company,
            phone=site.phone,
            city=site.city,
            country=site.country,
            username=site.username,
            password=site.password,
        )

    def get(self, key: str) -> str | None:
        return getattr(self, key, None)


def classify_field(name: str, meta: dict | None = None) -> str | None:
    """Return the canonical data key for a form field, or None to leave it alone."""
    meta = meta or {}
    haystacks = [
        name.lower(),
        str(meta.get("label", "")).lower(),
        str(meta.get("placeholder", "")).lower(),
    ]
    blob = " ".join(h for h in haystacks if h)

    if any(re.search(p, blob, re.I) for p in SKIP_PATTERNS):
        return None
    if meta.get("type") == "email":
        return "email"
    if meta.get("type") == "password":
        return "password"

    for key, pattern in PATTERNS:
        if re.search(pattern, name.lower(), re.I):
            return key
    for key, pattern in PATTERNS:
        if re.search(pattern, blob, re.I):
            return key
    return None


def is_honeypot(name: str, meta: dict) -> bool:
    """Invisible fields exist to catch bots - leaving them empty is the point."""
    low = name.lower()
    if low in HONEYPOT_HINTS:
        return True
    return meta.get("type") == "hidden" and any(h in low for h in ("url", "email", "name")) is False


def build_payload(form, data: SiteData) -> tuple[dict[str, str], list[str]]:
    """Fill a DetectedForm. Returns (payload, unmapped required field names)."""
    payload: dict[str, str] = {}
    unmapped: list[str] = []

    # hidden values (CSRF tokens and friends) go back exactly as received
    for name, value in form.fields.items():
        meta = form.field_meta.get(name, {})
        if meta.get("type") == "hidden":
            payload[name] = value
            continue

        key = classify_field(name, meta)
        if key is None:
            if meta.get("required"):
                unmapped.append(name)
            continue

        value = data.get(key)
        if not value:
            if meta.get("required"):
                unmapped.append(name)
            continue

        maxlen = meta.get("maxlength")
        if maxlen and str(maxlen).isdigit():
            value = value[: int(maxlen)]
        payload[name] = value

    # selects: choose the option closest to the configured category
    for name, options in form.selects.items():
        if not options:
            continue
        key = classify_field(name, form.field_meta.get(name, {}))
        wanted = (data.get(key) if key else None) or data.category
        payload[name] = _best_option(options, wanted)

    # agreement checkboxes (terms, rules) must be ticked to pass validation
    for name in form.checkboxes:
        meta = form.field_meta.get(name, {})
        if re.search(r"(agree|terms|rules|accept|confirm|reciprocal)", name, re.I):
            payload[name] = meta.get("value", "1")

    if form.submit_name:
        payload[form.submit_name] = form.submit_value or "Submit"

    return payload, unmapped


def _best_option(options: list[str], wanted: str | None) -> str:
    if not wanted:
        return _first_real(options)
    wanted_low = wanted.lower()
    for opt in options:
        if opt.lower() == wanted_low:
            return opt
    for opt in options:
        if wanted_low in opt.lower() or opt.lower() in wanted_low:
            return opt
    return _first_real(options)


def _first_real(options: list[str]) -> str:
    """Skip the 'Please select...' placeholder that most dropdowns open with."""
    for opt in options:
        low = opt.strip().lower()
        if low and low not in ("0", "-1", "") and not low.startswith(
            ("select", "choose", "please", "--", "none")
        ):
            return opt
    return options[0] if options else ""
