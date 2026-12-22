"""Tests for the submission engine: detection, mapping, posting, queueing."""
from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
import respx
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db.models import (
    STATUS_LIVE,
    SUB_FAILED,
    SUB_NO_FORM,
    SUB_SKIPPED_CAPTCHA,
    SUB_SKIPPED_EMAIL,
    SUB_SUBMITTED,
    Base,
    Opportunity,
    Submission,
    utcnow,
    TargetSite,
)
from app.submitter import engine as sub_engine
from app.submitter import runner
from app.submitter.field_map import SiteData, build_payload, classify_field
from app.submitter.form_detect import analyse, detect_blockers

SUBMIT_FORM = """
<html><body>
  <form id="searchform" action="/search"><input name="q"></form>
  <form action="/add-listing.php" method="post">
    <label for="txtURL">Website URL</label><input name="txtURL" required>
    <label for="sitename">Site Title</label><input name="sitename">
    <input name="owner_mail" type="email">
    <textarea name="full_description" maxlength="60"></textarea>
    <input name="meta_keywords">
    <select name="category">
      <option value="">-- Select --</option>
      <option value="Business">Business</option>
      <option value="Technology">Technology</option>
    </select>
    <input type="hidden" name="csrf_token" value="tok123">
    <input type="checkbox" name="agree_terms" value="yes">
    <input type="submit" name="btnSubmit" value="Add Site">
  </form>
</body></html>
"""

DATA = SiteData(
    url="https://mysite.com",
    title="My Site",
    email="me@mysite.com",
    description_long="A description that is comfortably longer than sixty characters in total.",
    keywords="seo, tools",
    category="Technology",
    owner_name="Owner",
)


@pytest.fixture()
def session():
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    s = sessionmaker(bind=eng, expire_on_commit=False)()
    yield s
    s.close()


# =========================================================================
# Detection
# =========================================================================


def test_the_search_box_is_not_mistaken_for_the_submission_form():
    a = analyse(SUBMIT_FORM, "https://dir.com/submit")
    assert a.usable
    assert a.form.action == "https://dir.com/add-listing.php"
    assert "q" not in a.form.fields


@pytest.mark.parametrize(
    "snippet,expected",
    [
        ('<div class="g-recaptcha" data-sitekey="x"></div>', "captcha"),
        ("<img src='/securimage/show.png'>", "captcha"),
        ("<div class='cf-turnstile'></div>", "captcha"),
        ("<p>We will send you an email with an activation link.</p>", "email_verification"),
        ("<p>Please verify your email to finish.</p>", "email_verification"),
        ("<p>You must be logged in to submit.</p>", "login_required"),
        ("<p>Premium listing: one-time fee applies.</p>", "paid"),
    ],
)
def test_blockers_are_detected(snippet, expected):
    html = f"<html><body>{snippet}<form action='/x'><input name='url'><input name='a'><input name='b'></form></body></html>"
    from app.submitter.form_detect import _visible_text
    from selectolax.parser import HTMLParser

    assert expected in detect_blockers(html, _visible_text(HTMLParser(html)))


def test_a_login_box_is_not_a_submission_form():
    html = """<form action="/login" method="post" class="site-login">
      <input name="username"><input name="password" type="password">
      <input type="submit" name="go" value="Log in"></form>"""
    assert analyse(html, "https://site.com/login").form is None


def test_a_registration_form_that_takes_a_url_is_usable():
    html = """<form action="/register" method="post">
      <input name="username"><input name="password" type="password">
      <input name="website"><input name="email" type="email">
      <input type="submit" name="go" value="Create account"></form>"""
    assert analyse(html, "https://site.com/register").usable


def test_javascript_only_page_reports_no_form():
    html = "<html><body><div id='root'></div><script>render()</script></body></html>"
    a = analyse(html, "https://site.com/submit")
    assert a.form is None and "no submission form" in a.reason


# =========================================================================
# Field mapping
# =========================================================================


@pytest.mark.parametrize(
    "name,expected",
    [
        ("txtURL", "url"), ("site_url", "url"), ("web_site_url", "url"),
        ("homepage", "url"), ("sitename", "title"), ("listing_title", "title"),
        ("owner_mail", "email"), ("full_description", "description_long"),
        ("meta_keywords", "keywords"), ("category", "category"),
        ("your_name", "owner_name"), ("company", "company"),
        ("captcha_code", None), ("csrf_token", None), ("security_answer", None),
    ],
)
def test_field_classification(name, expected):
    assert classify_field(name, {}) == expected


def test_payload_fills_what_it_can_and_leaves_captcha_alone():
    form = analyse(SUBMIT_FORM, "https://dir.com/submit").form
    payload, unmapped = build_payload(form, DATA)

    assert payload["txtURL"] == "https://mysite.com"
    assert payload["sitename"] == "My Site"
    assert payload["owner_mail"] == "me@mysite.com"
    assert payload["csrf_token"] == "tok123", "hidden tokens must be echoed back"
    assert payload["agree_terms"] == "yes", "terms checkbox must be ticked"
    assert payload["btnSubmit"] == "Add Site"
    assert len(payload["full_description"]) == 60, "maxlength must be honoured"
    assert unmapped == []


def test_select_avoids_the_please_choose_placeholder():
    form = analyse(SUBMIT_FORM, "https://dir.com/submit").form
    payload, _ = build_payload(form, DATA)
    assert payload["category"] == "Technology"


def test_select_falls_back_to_a_real_option_when_category_is_unknown():
    form = analyse(SUBMIT_FORM, "https://dir.com/submit").form
    payload, _ = build_payload(form, SiteData(url="https://x.com", title="X"))
    assert payload["category"] == "Business"   # not "-- Select --"


def test_required_field_we_cannot_fill_is_reported():
    html = """<form action="/s" method="post"><input name="url" required>
      <input name="tax_id" required><input name="title">
      <input type="submit" name="b" value="Go"></form>"""
    form = analyse(html, "https://dir.com/s").form
    _, unmapped = build_payload(form, DATA)
    assert unmapped == ["tax_id"]


# =========================================================================
# Posting and response reading
# =========================================================================


@respx.mock
def test_dry_run_never_posts():
    respx.get("https://dir.com/submit").mock(return_value=httpx.Response(200, text=SUBMIT_FORM))
    post = respx.post("https://dir.com/add-listing.php").mock(
        return_value=httpx.Response(200, text="thank you for your submission")
    )

    with sub_engine.make_client() as client:
        result = sub_engine.submit_one(client, "https://dir.com/submit", DATA, dry_run=True)

    assert result.status == sub_engine.SUB_PENDING_DRY
    assert not post.called, "a dry run must never send the form"
    assert result.fields_sent["txtURL"] == "https://mysite.com"


@respx.mock
def test_live_submission_reads_a_success_page():
    respx.get("https://dir.com/submit").mock(return_value=httpx.Response(200, text=SUBMIT_FORM))
    respx.post("https://dir.com/add-listing.php").mock(
        return_value=httpx.Response(200, text="<p>Thank you for your submission. Pending approval.</p>")
    )

    with sub_engine.make_client() as client:
        result = sub_engine.submit_one(client, "https://dir.com/submit", DATA, dry_run=False)

    assert result.status == SUB_SUBMITTED
    assert "accepted" in result.detail


@respx.mock
def test_live_submission_reads_a_rejection():
    respx.get("https://dir.com/submit").mock(return_value=httpx.Response(200, text=SUBMIT_FORM))
    respx.post("https://dir.com/add-listing.php").mock(
        return_value=httpx.Response(200, text="<form>This URL already exists in our database</form>")
    )

    with sub_engine.make_client() as client:
        result = sub_engine.submit_one(client, "https://dir.com/submit", DATA, dry_run=False)

    assert result.status == SUB_FAILED
    assert "already exists" in result.detail


@respx.mock
def test_captcha_page_is_skipped_without_posting():
    html = SUBMIT_FORM.replace("<input type='hidden'", "<div class='g-recaptcha'></div><input type='hidden'")
    html = SUBMIT_FORM.replace('<input type="hidden"', '<div class="g-recaptcha"></div><input type="hidden"')
    respx.get("https://dir.com/submit").mock(return_value=httpx.Response(200, text=html))
    post = respx.post("https://dir.com/add-listing.php")

    with sub_engine.make_client() as client:
        result = sub_engine.submit_one(client, "https://dir.com/submit", DATA, dry_run=False)

    assert result.status == SUB_SKIPPED_CAPTCHA
    assert not post.called


@respx.mock
def test_email_verification_page_is_skipped():
    html = SUBMIT_FORM + "<p>We will send you an email with an activation link.</p>"
    respx.get("https://dir.com/submit").mock(return_value=httpx.Response(200, text=html))

    with sub_engine.make_client() as client:
        result = sub_engine.submit_one(client, "https://dir.com/submit", DATA, dry_run=False)

    assert result.status == SUB_SKIPPED_EMAIL


@respx.mock
def test_javascript_page_is_recorded_not_pretended_away():
    respx.get("https://dir.com/submit").mock(
        return_value=httpx.Response(200, text="<div id='app'></div>")
    )
    with sub_engine.make_client() as client:
        result = sub_engine.submit_one(client, "https://dir.com/submit", DATA, dry_run=False)
    assert result.status == SUB_NO_FORM


# =========================================================================
# Queue behaviour
# =========================================================================


def _opportunity(session, url, kind="directory", score=0.8):
    root = url.split("/")[2]
    o = Opportunity(
        url=url, domain=root, root_domain=root, kind=kind, source="test",
        status=STATUS_LIVE, score=score, submission_url=url,
    )
    session.add(o)
    session.flush()
    return o


def _site(session):
    s = TargetSite(url="https://mine.com", domain="mine.com", title="Mine", daily_limit=10)
    session.add(s)
    session.flush()
    return s


def test_queue_skips_pairs_already_attempted(session):
    site = _site(session)
    a = _opportunity(session, "https://dir-a.com/submit")
    _opportunity(session, "https://dir-b.com/submit")
    session.add(
        Submission(opportunity_id=a.id, target_site_id=site.id, submit_url=a.url, status=SUB_SUBMITTED)
    )
    session.commit()

    queued = runner.queue_for_site(session, site, 10)
    assert [o.url for o in queued] == ["https://dir-b.com/submit"]


def test_queue_only_takes_live_submittable_opportunities(session):
    site = _site(session)
    _opportunity(session, "https://good.com/submit")
    dead = _opportunity(session, "https://dead.com/submit")
    dead.status = "dead"
    unknown = _opportunity(session, "https://vague.com/x")
    unknown.kind = "unknown"
    session.commit()

    assert [o.url for o in runner.queue_for_site(session, site, 10)] == ["https://good.com/submit"]


def test_queue_prefers_higher_scoring_pages(session):
    site = _site(session)
    _opportunity(session, "https://weak.com/submit", score=0.2)
    _opportunity(session, "https://strong.com/submit", score=0.9)
    session.commit()

    assert runner.queue_for_site(session, site, 1)[0].url == "https://strong.com/submit"


@respx.mock
def test_run_records_every_attempt_including_skips(session):
    _site(session)
    _opportunity(session, "https://cap.com/submit")
    _opportunity(session, "https://ok.com/submit")
    session.commit()

    respx.get("https://cap.com/submit").mock(
        return_value=httpx.Response(200, text=SUBMIT_FORM.replace(
            '<input type="hidden"', '<div class="g-recaptcha"></div><input type="hidden"'))
    )
    respx.get("https://ok.com/submit").mock(return_value=httpx.Response(200, text=SUBMIT_FORM))
    respx.post("https://ok.com/add-listing.php").mock(
        return_value=httpx.Response(200, text="Thank you for submitting, pending approval")
    )
    respx.post("https://cap.com/add-listing.php").mock(return_value=httpx.Response(200, text="x"))

    summary = runner.run(session, limit=10, dry_run=False)
    session.commit()

    statuses = {
        s.submit_url: s.status for s in session.execute(select(Submission)).scalars()
    }
    assert statuses["https://cap.com/submit"] == SUB_SKIPPED_CAPTCHA
    assert statuses["https://ok.com/submit"] == SUB_SUBMITTED
    assert summary["attempted"] == 2


@respx.mock
def test_successful_submission_becomes_a_tracked_backlink(session):
    from app.db.models import Backlink

    _site(session)
    _opportunity(session, "https://ok.com/submit")
    session.commit()

    respx.get("https://ok.com/submit").mock(return_value=httpx.Response(200, text=SUBMIT_FORM))
    respx.post("https://ok.com/add-listing.php").mock(
        return_value=httpx.Response(200, text="Thank you for your submission")
    )

    runner.run(session, limit=5, dry_run=False)
    session.commit()

    link = session.execute(select(Backlink)).scalar_one()
    assert link.target_url == "https://mine.com/"
    assert link.status == "pending"      # nothing is believed until verified
    sub = session.execute(select(Submission)).scalar_one()
    assert sub.backlink_id == link.id


@respx.mock
def test_dry_run_does_not_block_the_later_live_run(session):
    """A dry run only previews; the same pair must still be submittable live."""
    _site(session)
    _opportunity(session, "https://ok.com/submit")
    session.commit()

    respx.get("https://ok.com/submit").mock(return_value=httpx.Response(200, text=SUBMIT_FORM))
    post = respx.post("https://ok.com/add-listing.php").mock(
        return_value=httpx.Response(200, text="Thank you for your submission")
    )

    runner.run(session, limit=5, dry_run=True)
    session.commit()
    assert not post.called
    assert session.execute(select(Submission)).scalar_one().status == "pending"

    runner.run(session, limit=5, dry_run=False)
    session.commit()
    assert post.called
    sub = session.execute(select(Submission)).scalar_one()   # same row, not a duplicate
    assert sub.status == SUB_SUBMITTED
    assert sub.attempts == 1

    # and a finished pair is never posted twice
    before = post.call_count
    runner.run(session, limit=5, dry_run=False)
    assert post.call_count == before


def test_reachability_report_counts_what_policy_blocked(session):
    site = _site(session)
    for i, status in enumerate(
        [SUB_SUBMITTED, SUB_SKIPPED_CAPTCHA, SUB_SKIPPED_CAPTCHA, SUB_NO_FORM]
    ):
        o = _opportunity(session, f"https://d{i}.com/submit")
        session.add(
            Submission(opportunity_id=o.id, target_site_id=site.id, submit_url=o.url, status=status)
        )
    session.commit()

    rep = runner.reachability_report(session)
    assert rep["total_attempts"] == 4
    assert rep["reachable"] == 1
    assert rep["reachable_pct"] == 25.0
    assert rep["by_status"][SUB_SKIPPED_CAPTCHA] == 2


@respx.mock
def test_skipped_pages_do_not_use_up_the_budget(session):
    """With limit=1, two captcha pages must not stop the one usable form."""
    _site(session)
    _opportunity(session, "https://cap1.com/submit", score=0.9)
    _opportunity(session, "https://cap2.com/submit", score=0.8)
    _opportunity(session, "https://ok.com/submit", score=0.1)
    session.commit()

    captcha = SUBMIT_FORM.replace('<input type="hidden"', '<div class="g-recaptcha"></div><input type="hidden"')
    respx.get("https://cap1.com/submit").mock(return_value=httpx.Response(200, text=captcha))
    respx.get("https://cap2.com/submit").mock(return_value=httpx.Response(200, text=captcha))
    respx.get("https://ok.com/submit").mock(return_value=httpx.Response(200, text=SUBMIT_FORM))
    post = respx.post("https://ok.com/add-listing.php").mock(
        return_value=httpx.Response(200, text="Thank you for your submission"))

    summary = runner.run(session, limit=1, dry_run=False, scan=10)
    assert post.called
    assert summary.get(SUB_SUBMITTED) == 1
    assert summary.get(SUB_SKIPPED_CAPTCHA) == 2


def test_rule_text_on_the_form_page_is_not_a_rejection():
    form_page = "<html><body><p>Duplicate submissions are deleted.</p><form></form></body></html>"
    reply = httpx.Response(200, text="<html><body><p>Duplicate submissions are deleted.</p>"
                                     "<p>Thanks, your link is in the queue</p></body></html>")
    status, detail = sub_engine.read_response(reply, before=form_page)
    assert status == SUB_SUBMITTED, detail


@respx.mock
def test_one_listing_per_directory_per_site(session):
    _site(session)
    _opportunity(session, "https://dir.com/submit?c=1", score=0.9)
    _opportunity(session, "https://dir.com/submit?c=2", score=0.8)
    session.commit()
    respx.get(url__regex=r"https://dir\.com/submit\?c=\d").mock(
        return_value=httpx.Response(200, text=SUBMIT_FORM))
    post = respx.post("https://dir.com/add-listing.php").mock(
        return_value=httpx.Response(200, text="Thank you for your submission"))

    runner.run(session, limit=5, dry_run=False, scan=10)
    assert post.call_count == 1


# --- regressions found in review -------------------------------------------
def _site2(session, dom="two.com", email="me@two.com"):
    s = TargetSite(url=f"https://{dom}", domain=dom, title="Two", email=email,
                   description_short="Two", category="Business", daily_limit=10)
    session.add(s)
    session.flush()
    return s


@respx.mock
def test_dry_run_covers_every_site_not_only_the_first(session):
    _site(session)
    _site2(session)
    _opportunity(session, "https://ok.com/submit")
    session.commit()
    respx.get("https://ok.com/submit").mock(return_value=httpx.Response(200, text=SUBMIT_FORM))
    runner.run(session, limit=1, dry_run=True)
    rows = list(session.execute(select(Submission)).scalars())
    assert sorted(r.target_site_id for r in rows) == [1, 2]


@respx.mock
def test_a_failure_from_one_sites_data_does_not_block_the_page_for_others(session):
    a = _site(session)
    a.email = None                     # this site cannot fill the required email
    b = _site2(session)
    _opportunity(session, "https://ok.com/submit")
    session.commit()
    form = SUBMIT_FORM.replace('name="owner_mail" type="email"', 'name="owner_mail" type="email" required')
    respx.get("https://ok.com/submit").mock(return_value=httpx.Response(200, text=form))
    respx.post("https://ok.com/add-listing.php").mock(
        return_value=httpx.Response(200, text="Thank you for your submission"))

    runner.run(session, limit=5, dry_run=False, site_id=a.id)
    assert [o.url for o in runner.queue_for_site(session, b, 10)] == ["https://ok.com/submit"]


@respx.mock
def test_a_field_no_site_can_fill_blocks_the_page_for_every_site(session):
    a = _site(session)
    b = _site2(session)
    _opportunity(session, "https://ok.com/submit")
    session.commit()
    form = SUBMIT_FORM.replace("</form>", '<input name="tool_name" required></form>')
    get = respx.get("https://ok.com/submit").mock(return_value=httpx.Response(200, text=form))

    runner.run(session, limit=5, dry_run=False, site_id=a.id)
    assert get.call_count == 1
    assert runner.queue_for_site(session, b, 10) == []      # b is not sent to fetch it again


@respx.mock
def test_a_password_no_site_has_blocks_the_page_for_every_site(session):
    a = _site(session)
    b = _site2(session)
    _opportunity(session, "https://ok.com/submit")
    session.commit()
    form = SUBMIT_FORM.replace("</form>", '<input name="password" type="password" required></form>')
    get = respx.get("https://ok.com/submit").mock(return_value=httpx.Response(200, text=form))

    runner.run(session, limit=5, dry_run=False, site_id=a.id)
    assert get.call_count == 1
    assert runner.queue_for_site(session, b, 10) == []

    b.password = "s3cret"                             # now a site could fill it
    session.commit()
    assert [o.url for o in runner.queue_for_site(session, b, 10)] == ["https://ok.com/submit"]


@respx.mock
def test_a_page_that_is_down_is_not_fetched_for_every_site(session):
    a = _site(session)
    b = _site2(session)
    _opportunity(session, "https://down.com/submit")
    session.commit()
    get = respx.get("https://down.com/submit").mock(side_effect=httpx.ConnectError("refused"))

    runner.run(session, limit=5, dry_run=False, site_id=a.id)
    assert get.call_count == 1
    assert runner.queue_for_site(session, b, 10) == []

    row = session.scalars(select(Submission)).one()   # 13 hours later it is tried again
    row.attempted_at = row.attempted_at - timedelta(hours=13)
    session.commit()
    assert [o.url for o in runner.queue_for_site(session, b, 10)] == ["https://down.com/submit"]


@respx.mock
def test_a_field_labelled_as_nothing_a_site_holds_blocks_every_site(session):
    a = _site(session)
    b = _site2(session)
    _opportunity(session, "https://ok.com/submit")
    session.commit()
    # the name hints at contact data, but the label says it is a quiz
    form = SUBMIT_FORM.replace(
        "</form>", '<label for="ia_contact_challenge">What is 3 + 4?</label>'
                   '<input id="ia_contact_challenge" name="ia_contact_challenge" required></form>')
    get = respx.get("https://ok.com/submit").mock(return_value=httpx.Response(200, text=form))

    runner.run(session, limit=5, dry_run=False, site_id=a.id)
    row = session.scalars(select(Submission)).one()
    assert row.blockers == ["unfilled:-"]
    assert get.call_count == 1
    assert runner.queue_for_site(session, b, 10) == []


def test_yesterdays_cycle_does_not_use_up_todays_caps(session):
    site = _site(session)
    o = _opportunity(session, "https://dir-a.com/submit")
    now = utcnow()
    session.add(Submission(opportunity_id=o.id, target_site_id=site.id, submit_url=o.url,
                           status=SUB_SUBMITTED, attempts=1,
                           attempted_at=now - timedelta(hours=23)))   # yesterday's run, a bit later
    session.commit()
    assert runner.submitted_today(session, site.id) == 0
    assert runner._directory_load_today(session) == {}

    o2 = _opportunity(session, "https://dir-a.com/add")
    session.add(Submission(opportunity_id=o2.id, target_site_id=site.id, submit_url=o2.url,
                           status=SUB_SUBMITTED, attempts=1,
                           attempted_at=now - timedelta(hours=2)))    # earlier today
    session.commit()
    assert runner.submitted_today(session, site.id) == 1
    assert runner._directory_load_today(session) == {"dir-a.com": 1}


@respx.mock
def test_a_directory_that_rejected_two_sites_gets_no_more_forms(session):
    _site(session)
    _site2(session)
    third = _site2(session, "three.com", "me@three.com")
    _opportunity(session, "https://ok.com/submit")
    session.commit()
    respx.get("https://ok.com/submit").mock(return_value=httpx.Response(200, text=SUBMIT_FORM))
    post = respx.post("https://ok.com/add-listing.php").mock(
        return_value=httpx.Response(405))

    runner.run(session, limit=5, dry_run=False)
    assert post.call_count == 2                       # the third site is spared
    assert runner.queue_for_site(session, third, 10) == []


@respx.mock
def test_a_directory_that_starts_refusing_is_left_for_tomorrow(session):
    _site(session)
    _site2(session)
    _site2(session, "three.com", "me@three.com")
    fourth = _site2(session, "four.com", "me@four.com")
    _opportunity(session, "https://ok.com/submit")
    session.commit()
    respx.get("https://ok.com/submit").mock(return_value=httpx.Response(200, text=SUBMIT_FORM))
    post = respx.post("https://ok.com/add-listing.php").mock(side_effect=[
        httpx.Response(200, text="Thank you for your submission"),
        httpx.Response(405),
        httpx.Response(405),
        httpx.Response(200, text="Thank you for your submission"),
    ])

    summary = runner.run(session, limit=5, dry_run=False)
    assert post.call_count == 3                 # accepted, refused, refused - then it waits
    assert summary.get("deferred") == 1
    # not given up on: it accepted a form, so the fourth site keeps the page queued
    assert [o.url for o in runner.queue_for_site(session, fourth, 10)] == ["https://ok.com/submit"]


@respx.mock
def test_a_crash_after_the_post_never_sends_the_form_again(session, monkeypatch):
    _site(session)
    _opportunity(session, "https://ok.com/submit")
    session.commit()
    respx.get("https://ok.com/submit").mock(return_value=httpx.Response(200, text=SUBMIT_FORM))
    post = respx.post("https://ok.com/add-listing.php").mock(
        return_value=httpx.Response(200, text="Thank you for your submission"))

    def boom(*a, **k):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(runner, "add_backlink", boom)
    with pytest.raises(RuntimeError):
        runner.run(session, limit=5, dry_run=False)
    session.rollback()

    monkeypatch.undo()
    runner.run(session, limit=5, dry_run=False)
    assert post.call_count == 1
    sub = session.execute(select(Submission)).scalar_one()
    assert sub.status == "posting" and sub.attempts == 1   # outcome unknown, never resent


@respx.mock
def test_other_pages_of_a_directory_already_posted_to_are_recorded_once(session):
    _site(session)
    _opportunity(session, "https://dir.com/submit?c=1", score=0.9)
    _opportunity(session, "https://dir.com/submit?c=2", score=0.8)
    session.commit()
    get = respx.get(url__regex=r"https://dir\.com/submit\?c=\d").mock(
        return_value=httpx.Response(200, text=SUBMIT_FORM))
    respx.post("https://dir.com/add-listing.php").mock(
        return_value=httpx.Response(200, text="Thank you for your submission"))

    runner.run(session, limit=5, dry_run=False, scan=10)
    calls = get.call_count
    runner.run(session, limit=5, dry_run=False, scan=10)
    assert get.call_count == calls                        # nothing left to fetch
    statuses = sorted(s.status for s in session.execute(select(Submission)).scalars())
    assert statuses == ["skipped_duplicate", SUB_SUBMITTED]


@respx.mock
def test_sites_with_directories_off_are_never_submitted(session):
    site = _site(session)
    site.directories = False
    _opportunity(session, "https://ok.com/submit")
    session.commit()
    get = respx.get("https://ok.com/submit").mock(return_value=httpx.Response(200, text=SUBMIT_FORM))
    summary = runner.run(session, limit=5, dry_run=False)
    assert summary["attempted"] == 0 and not get.called


@respx.mock
def test_one_directory_gets_at_most_its_daily_share_across_sites(session, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "submitter_per_directory_daily", 1)
    _site(session)
    _site2(session)
    _opportunity(session, "https://ok.com/submit")
    session.commit()
    get = respx.get("https://ok.com/submit").mock(return_value=httpx.Response(200, text=SUBMIT_FORM))
    post = respx.post("https://ok.com/add-listing.php").mock(
        return_value=httpx.Response(200, text="Thank you for your submission"))
    summary = runner.run(session, limit=5, dry_run=False)
    assert post.call_count == 1 and summary.get("deferred") == 1
    # site 1: preview GET + fresh GET before the POST; site 2 is not fetched
    assert get.call_count == 2


def test_priority_domains_go_first_then_the_least_served_sites(session, tmp_path, monkeypatch):
    sites = [TargetSite(url=f"https://s{i}.com", domain=f"s{i}.com", title=f"S{i}", daily_limit=10)
             for i in range(4)]
    session.add_all(sites)
    session.flush()
    opps = [_opportunity(session, f"https://dir{i}.example/add") for i in range(3)]
    for o in opps:       # s0 has been served three times, s1 once, s2/s3 never
        session.add(Submission(opportunity_id=o.id, target_site_id=sites[0].id, submit_url=o.url,
                               status=SUB_SUBMITTED))
    session.add(Submission(opportunity_id=opps[0].id, target_site_id=sites[1].id, submit_url=opps[0].url,
                           status=SUB_SUBMITTED))
    session.flush()
    prio = tmp_path / "prio.txt"
    prio.write_text("# my list\nwww.s3.com\n", encoding="utf-8")
    monkeypatch.setattr(runner.settings, "submit_priority_domains", str(prio))

    order = [s.domain for s in runner.order_sites(session, sites)]
    assert order == ["s3.com", "s2.com", "s1.com", "s0.com"]

    monkeypatch.setattr(runner.settings, "submit_priority_domains", "")
    assert [s.domain for s in runner.order_sites(session, sites)][0] == "s2.com"
