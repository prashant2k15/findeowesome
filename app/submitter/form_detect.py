"""Read a submission page: find the form, and decide whether we can use it.

The most valuable thing this module produces is not a successful submission -
it is an honest *blocker* list. Knowing that 60% of your directories need a
captcha, before spending a night failing on them, is what turns a list of URLs
into a plan.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urljoin

from selectolax.parser import HTMLParser

# --- blockers ------------------------------------------------------------
BLOCK_CAPTCHA = "captcha"
BLOCK_EMAIL_VERIFY = "email_verification"
BLOCK_LOGIN = "login_required"
BLOCK_PAID = "paid"

CAPTCHA_MARKERS = (
    "g-recaptcha", "recaptcha", "h-captcha", "hcaptcha", "cf-turnstile",
    "turnstile", "captcha_code", "captcha-image", "securimage", "kcaptcha",
    "data-sitekey", "friendlycaptcha", "arkoselabs", "funcaptcha",
)
CAPTCHA_TEXT = ("enter the code", "type the characters", "prove you are human",
                "i'm not a robot", "security code shown", "verification code shown")

EMAIL_VERIFY_TEXT = (
    "verification email", "verify your email", "confirmation email",
    "confirm your email", "activation link", "activation email",
    "we will send you an email", "check your inbox", "reciprocal link",
    "email confirmation", "validate your email",
)

LOGIN_TEXT = (
    "you must be logged in", "please log in to submit", "login required",
    "members only", "sign in to continue", "register to submit",
)

PAID_TEXT = (
    "paid submission", "premium listing", "submission fee", "featured listing $",
    "pay to list", "one-time fee", "listing price",
)

# --- form scoring --------------------------------------------------------
SUBMIT_FORM_HINTS = (
    "submit", "add", "listing", "directory", "site", "url", "website", "link",
)
SEARCH_FORM_HINTS = ("search", "query", "find", "s=", "keyword")


@dataclass
class DetectedForm:
    action: str
    method: str = "post"
    fields: dict[str, str] = field(default_factory=dict)      # name -> current value
    field_meta: dict[str, dict] = field(default_factory=dict)  # name -> {type,label,required}
    selects: dict[str, list[str]] = field(default_factory=dict)
    checkboxes: list[str] = field(default_factory=list)
    submit_name: str | None = None
    submit_value: str | None = None
    score: float = 0.0


@dataclass
class PageAnalysis:
    blockers: list[str] = field(default_factory=list)
    form: DetectedForm | None = None
    reason: str = ""

    @property
    def usable(self) -> bool:
        return self.form is not None and not self.blockers


def analyse(html: str, page_url: str, allow_blockers: tuple[str, ...] = ()) -> PageAnalysis:
    """Find the best submission form and list what stands in the way."""
    tree = HTMLParser(html or "")
    text = _visible_text(tree)

    blockers = detect_blockers(html or "", text)
    blockers = [b for b in blockers if b not in allow_blockers]

    form = best_form(tree, page_url)
    if form is None:
        return PageAnalysis(blockers=blockers, form=None, reason="no submission form found")
    if blockers:
        return PageAnalysis(blockers=blockers, form=form, reason=f"blocked by {', '.join(blockers)}")
    return PageAnalysis(blockers=[], form=form, reason="ok")


def detect_blockers(html: str, text: str | None = None) -> list[str]:
    """What would stop an unattended submission from succeeding here."""
    low_html = (html or "").lower()
    low_text = (text if text is not None else "").lower()
    found: list[str] = []

    if any(m in low_html for m in CAPTCHA_MARKERS) or any(t in low_text for t in CAPTCHA_TEXT):
        found.append(BLOCK_CAPTCHA)
    if any(t in low_text for t in EMAIL_VERIFY_TEXT):
        found.append(BLOCK_EMAIL_VERIFY)
    if any(t in low_text for t in LOGIN_TEXT):
        found.append(BLOCK_LOGIN)
    if any(t in low_text for t in PAID_TEXT):
        found.append(BLOCK_PAID)
    return found


def best_form(tree: HTMLParser, page_url: str) -> DetectedForm | None:
    """Pick the form most likely to be the submission form, not the search box."""
    best: DetectedForm | None = None

    for node in tree.css("form"):
        parsed = _parse_form(node, page_url)
        if parsed is None:
            continue
        if best is None or parsed.score > best.score:
            best = parsed

    if best is None or best.score <= 0:
        return None
    return best


def _parse_form(node, page_url: str) -> DetectedForm | None:
    action = urljoin(page_url, (node.attributes.get("action") or "").strip() or page_url)
    method = (node.attributes.get("method") or "post").lower()
    form = DetectedForm(action=action, method="post" if method == "post" else "get")

    text_inputs = 0
    for inp in node.css("input, textarea, select"):
        name = (inp.attributes.get("name") or "").strip()
        if not name:
            continue
        tag = inp.tag
        itype = (inp.attributes.get("type") or ("textarea" if tag == "textarea" else "text")).lower()

        if itype in ("submit", "button", "image", "reset"):
            if itype == "submit":
                form.submit_name = name
                form.submit_value = inp.attributes.get("value") or "Submit"
            continue
        if itype == "hidden":
            form.fields[name] = inp.attributes.get("value") or ""
            form.field_meta[name] = {"type": "hidden"}
            continue
        if itype in ("checkbox", "radio"):
            form.checkboxes.append(name)
            form.field_meta[name] = {"type": itype, "value": inp.attributes.get("value") or "1"}
            continue
        if tag == "select":
            options = [
                (o.attributes.get("value") or o.text(strip=True))
                for o in inp.css("option")
                if (o.attributes.get("value") or o.text(strip=True))
            ]
            form.selects[name] = options
            form.field_meta[name] = {"type": "select", "label": _label_for(node, name)}
            continue

        text_inputs += 1
        form.fields[name] = inp.attributes.get("value") or ""
        form.field_meta[name] = {
            "type": itype,
            "label": _label_for(node, name),
            "placeholder": inp.attributes.get("placeholder") or "",
            # boolean attributes parse as {"required": None}, so test for
            # presence of the key, never for a truthy value
            "required": "required" in inp.attributes,
            "maxlength": inp.attributes.get("maxlength") or "",
        }

    if text_inputs == 0:
        return None

    form.score = _score_form(node, form, text_inputs)
    return form


def _score_form(node, form: DetectedForm, text_inputs: int) -> float:
    """A search box has one field and says 'search'. A submission form does not."""
    blob = " ".join(
        [
            (node.attributes.get("action") or ""),
            (node.attributes.get("id") or ""),
            (node.attributes.get("class") or ""),
            (node.attributes.get("name") or ""),
            " ".join(form.fields),
            " ".join(form.selects),
            form.submit_value or "",
        ]
    ).lower()

    # A login box is not a submission form: password field, one or two text
    # inputs, and nowhere to put a URL. Reject it outright rather than letting
    # the keyword score drag it in.
    has_password = any(m.get("type") == "password" for m in form.field_meta.values())
    has_url_field = any(
        re.search(r"(url|website|site|link|homepage)", n, re.I) for n in form.fields
    )
    if has_password and text_inputs <= 2 and not has_url_field:
        return -1.0

    score = 0.0
    if any(h in blob for h in SUBMIT_FORM_HINTS):
        score += 1.0
    if any(h in blob for h in SEARCH_FORM_HINTS):
        score -= 1.5
    if text_inputs >= 3:
        score += 1.0
    if text_inputs == 1:
        score -= 0.5

    # a field that wants a URL is the single strongest signal
    if any(re.search(r"(url|website|site|link|homepage)", n, re.I) for n in form.fields):
        score += 1.5
    if any(re.search(r"(email|mail)", n, re.I) for n in form.fields):
        score += 0.5
    if any(re.search(r"(desc|about|summary|comment)", n, re.I) for n in form.fields):
        score += 0.5
    if form.method == "get":
        score -= 0.5
    return score


def _label_for(form_node, name: str) -> str:
    """Best-effort label text for a field, used for fuzzy mapping."""
    for lbl in form_node.css("label"):
        for_attr = (lbl.attributes.get("for") or "").strip()
        if for_attr and (for_attr == name or name in for_attr):
            return lbl.text(strip=True)[:120]
    return ""


def _visible_text(tree: HTMLParser) -> str:
    body = tree.body
    if body is None:
        return ""
    for tag in ("script", "style", "noscript"):
        for n in body.css(tag):
            n.decompose()
    return re.sub(r"\s+", " ", body.text(separator=" ", strip=True))[:200_000]
