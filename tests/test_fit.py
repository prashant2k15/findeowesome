"""The last gate before a form is filled: is it a real, on-topic listing form?"""
from __future__ import annotations

from app.submitter.field_map import SiteData, build_payload
from app.submitter.fit import rejection
from app.submitter.form_detect import analyse

DATA = SiteData(url="https://mine.com", title="Mine", email="info@mine.com",
                description_long="A health site.", category="Health")


def _check(html: str, url: str = "https://dir.example/submit.php"):
    a = analyse(html, url)
    assert a.form is not None
    payload, _ = build_payload(a.form, DATA)
    return rejection(a.form, payload, html, url)


GENERAL = """<html><head><title>Free Web Directory - Submit Your Site</title></head><body>
<form action="/submit.php" method="post">
  <input name="url"><input name="title"><input name="email" type="email">
  <textarea name="description"></textarea><input type="submit" value="Submit">
</form></body></html>"""


def test_general_directory_passes():
    assert _check(GENERAL) is None


def test_blog_comment_form_is_rejected():
    html = """<html><head><title>My recipe blog</title></head><body>
    <form action="https://blog.example/wp-comments-post.php" method="post">
      <textarea name="comment"></textarea><input name="author"><input name="email">
      <input name="url"><input type="submit" value="Post Comment"></form></body></html>"""
    assert "comment" in _check(html, "https://blog.example/2026/01/post/")


def test_newsletter_box_is_rejected():
    html = GENERAL.replace('action="/submit.php"', 'action="/newsletter/subscribe"')
    assert "not a listing form" in _check(html)


def test_url_only_scanner_is_rejected():
    html = """<html><head><title>Add URL - site scanner</title></head><body>
    <form action="/check" method="post"><input name="url"><input name="website">
    <input type="submit" value="Scan"></form></body></html>"""
    assert "needs a URL field plus" in _check(html, "https://checker.example/")


def test_off_topic_niche_directory_is_rejected():
    html = GENERAL.replace("Free Web Directory - Submit Your Site", "Submit your AI tool | Best AI Tools")
    assert "off-topic" in _check(html, "https://aitools.example/submit")


def test_page_that_is_not_a_directory_is_rejected():
    html = GENERAL.replace("Free Web Directory - Submit Your Site", "Photography portfolio").replace(
        'value="Submit"', 'value="Send"').replace('action="/submit.php"', 'action="/form-handler"')
    assert "not a general web directory" in _check(html, "https://photos.example/form")
