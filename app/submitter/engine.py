"""The submission engine: fetch the page, fill the form, post it, read the result.

Plain HTTP only, on purpose. Under a no-captcha, no-mailbox policy the sites
that can actually succeed are the ones with a plain HTML form, and those need
no browser - which keeps this runnable on a 2 GB VPS alongside everything else.
A JS-only form is recorded as `no_form` rather than pretended away.

Nothing here retries aggressively, and nothing submits to the same site twice:
a directory that sees the same listing three times deletes all three.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass

import httpx
from selectolax.parser import HTMLParser

from app.config import settings
from app.db.models import (
    SUB_FAILED,
    SUB_NO_FORM,
    SUB_SKIPPED_CAPTCHA,
    SUB_SKIPPED_EMAIL,
    SUB_SKIPPED_LOGIN,
    SUB_SKIPPED_PAID,
    SUB_SUBMITTED,
)
from app.submitter import fit
from app.submitter.field_map import SiteData, build_payload, classify_field
from app.submitter.form_detect import (
    BLOCK_CAPTCHA,
    BLOCK_EMAIL_VERIFY,
    BLOCK_LOGIN,
    BLOCK_PAID,
    analyse,
)

log = logging.getLogger(__name__)

BLOCKER_STATUS = {
    BLOCK_CAPTCHA: SUB_SKIPPED_CAPTCHA,
    BLOCK_EMAIL_VERIFY: SUB_SKIPPED_EMAIL,
    BLOCK_LOGIN: SUB_SKIPPED_LOGIN,
    BLOCK_PAID: SUB_SKIPPED_PAID,
}

SUCCESS_TEXT = (
    "thank you for your submission", "thank you for submitting",
    "successfully submitted", "submission received", "has been received",
    "your site has been added", "added successfully", "pending approval",
    "awaiting approval", "under review", "will be reviewed",
    "successfully added", "submission successful", "thanks for submitting",
)
FAILURE_TEXT = (
    "already exists", "already been submitted", "already in our database",
    "duplicate", "invalid url", "please fill", "required field",
    "error occurred", "not accepted", "was rejected", "invalid email",
    "please enter", "must be filled", "invalid captcha", "incorrect code",
)


UNFILLED = "unfilled:"   # blocker prefix: a required field and the data it needs


@dataclass
class SubmitResult:
    status: str
    http_status: int | None = None
    result_url: str | None = None
    detail: str = ""
    fields_sent: dict | None = None
    blockers: list[str] | None = None
    method: str | None = None
    posted: bool = False      # True once the form was actually sent


def make_client() -> httpx.Client:
    """A session: many directory scripts set a cookie on the form page."""
    return httpx.Client(
        timeout=settings.request_timeout,
        headers={
            "User-Agent": settings.submitter_user_agent or settings.user_agent,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
        },
        follow_redirects=True,
        max_redirects=5,
        verify=False,
    )


def submit_one(
    client: httpx.Client,
    submit_url: str,
    data: SiteData,
    dry_run: bool = True,
    allow_blockers: tuple[str, ...] = (),
) -> SubmitResult:
    """Attempt one submission. With dry_run=True nothing is ever posted."""
    try:
        page = client.get(submit_url)
    except Exception as exc:
        return SubmitResult(SUB_FAILED, detail=f"{type(exc).__name__}: {exc}"[:300])

    if page.status_code >= 400:
        return SubmitResult(SUB_FAILED, http_status=page.status_code, detail="page unavailable")

    analysis = analyse(page.text, str(page.url), allow_blockers=allow_blockers)

    if analysis.blockers:
        first = analysis.blockers[0]
        return SubmitResult(
            BLOCKER_STATUS.get(first, SUB_FAILED),
            http_status=page.status_code,
            detail=analysis.reason,
            blockers=analysis.blockers,
        )
    if analysis.form is None:
        return SubmitResult(
            SUB_NO_FORM,
            http_status=page.status_code,
            detail="no plain HTML submission form (likely JavaScript-rendered)",
        )

    form = analysis.form
    payload, unmapped = build_payload(form, data)

    if unmapped:
        return SubmitResult(
            SUB_FAILED,
            http_status=page.status_code,
            detail=f"required fields we cannot fill: {', '.join(unmapped[:6])}",
            fields_sent=payload,
            method=form.method,
            # what each field would have needed ("-" = nothing a site holds),
            # so the queue can tell a site gap from a form no site can fill
            blockers=[f"{UNFILLED}{classify_field(n, form.field_meta.get(n, {})) or '-'}"
                      for n in unmapped],
        )
    if not any(re.search(r"(url|site|link|web)", k, re.I) for k in payload):
        return SubmitResult(
            SUB_FAILED,
            http_status=page.status_code,
            detail="form has no field that accepts a website URL",
            fields_sent=payload,
            method=form.method,
        )

    unfit = fit.rejection(form, payload, page.text, str(page.url))
    if unfit:
        return SubmitResult(
            SUB_NO_FORM,
            http_status=page.status_code,
            detail=unfit,
            fields_sent=payload,
            method=form.method,
        )

    if dry_run:
        return SubmitResult(
            SUB_PENDING_DRY,
            http_status=page.status_code,
            detail=f"dry run: would POST {len(payload)} fields to {form.action}",
            fields_sent=payload,
            method=form.method,
            result_url=form.action,
        )

    time.sleep(settings.per_domain_delay)
    try:
        if form.method == "get":
            resp = client.get(form.action, params=payload)
        else:
            resp = client.post(form.action, data=payload)
    except Exception as exc:
        return SubmitResult(
            SUB_FAILED,
            detail=f"{type(exc).__name__}: {exc}"[:300],
            fields_sent=payload,
            method=form.method,
            posted=True,   # it may have reached the site: never resend
        )

    status, detail = read_response(resp, before=page.text)
    return SubmitResult(
        status,
        http_status=resp.status_code,
        result_url=str(resp.url),
        detail=detail,
        fields_sent=payload,
        method=form.method,
        posted=True,
    )


# a dry run is not a real status in the database; callers map it themselves
SUB_PENDING_DRY = "dry_run"


def read_response(resp: httpx.Response, before: str | None = None) -> tuple[str, str]:
    """Decide what the site actually did with the submission.

    ``before`` is the form page as first loaded. Directory pages print their
    rules ("duplicate submissions are deleted", "adult sites not accepted"),
    so a phrase that was already on the form page is a rule, not a verdict,
    and is ignored.
    """
    if resp.status_code >= 400:
        return SUB_FAILED, f"HTTP {resp.status_code}"

    text = _visible_text(resp.text).lower()
    already = _visible_text(before).lower() if before else ""

    for phrase in SUCCESS_TEXT:
        if phrase in text and phrase not in already:
            return SUB_SUBMITTED, f"accepted: '{phrase}'"
    for phrase in FAILURE_TEXT:
        if phrase in text and phrase not in already:
            return SUB_FAILED, f"rejected: '{phrase}'"

    # No wording either way. Most directory scripts redirect to a thank-you
    # page on success and re-render the form on failure, so use that.
    if "form" not in resp.text.lower()[:200_000]:
        return SUB_SUBMITTED, "no form returned - probably accepted (unconfirmed)"
    return SUB_FAILED, "form re-rendered, no success message - probably rejected"


def _visible_text(html: str) -> str:
    tree = HTMLParser(html or "")
    if tree.body is None:
        return ""
    for tag in ("script", "style", "noscript"):
        for n in tree.body.css(tag):
            n.decompose()
    return re.sub(r"\s+", " ", tree.body.text(separator=" ", strip=True))[:100_000]
