"""One CSV answering "where were backlinks built for my sites?".

Two files, both rewritten on every export:

* ``backlinks_report.csv`` - one row per tracked backlink (instant pages and
  accepted form submissions), with the status the tracker last saw.
* ``submission_attempts.csv`` - every form attempt, including skips, with
  the reason, so nothing that was tried is hidden.
"""
from __future__ import annotations

import csv
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.instant.templates import site_root
from app.db.models import Backlink, InstantAttempt, Submission, TargetSite

REPORT_COLUMNS = [
    "your_site", "backlink_page", "backlink_domain", "links_to", "method",
    "status", "dofollow", "rel", "anchor", "http_status", "first_seen_live",
    "last_checked", "notes",
]
ATTEMPT_COLUMNS = [
    "your_site", "submit_page", "status", "detail", "http_status", "attempted_at",
]
SUMMARY_COLUMNS = ["your_site", "product", "live_links", "dofollow_live", "linking_domains",
                   "awaiting_approval"]


def _iso(dt) -> str:
    return dt.strftime("%Y-%m-%d %H:%M") if dt else ""


def _method(project: str | None) -> tuple[str, str]:
    project = project or ""
    if project.startswith("instant:"):
        return "instant page", project.split(":", 1)[1]
    if project.startswith("submission:"):
        return "form submission", project.split(":", 1)[1]
    return "manual", project


def export(session: Session, out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    all_sites = list(session.execute(select(TargetSite)).scalars())
    sites = {s.id: s.domain for s in all_sites}
    product = {s.domain: s.title for s in all_sites}

    # only links to sites you registered: old test rows stay out of the report
    yours = set(sites.values())
    # instant links: show the page exactly as it was loaded (http/www kept),
    # not the canonical form used for de-duplication
    real_page: dict[int, str] = {}
    for bid, url in session.execute(
        select(InstantAttempt.backlink_id, InstantAttempt.final_url)
        .where(InstantAttempt.backlink_id.is_not(None), InstantAttempt.status == "linked")
    ):
        if url:
            real_page.setdefault(bid, url)
    rows = []
    for b in session.execute(select(Backlink).order_by(Backlink.target_domain, Backlink.id)).scalars():
        method, site = _method(b.project)
        if yours and not ({site, site_root(b.target_url or ""), b.target_domain} & yours):
            continue
        rows.append({
            "your_site": site or b.target_domain,
            "backlink_page": real_page.get(b.id, b.source_url),
            "backlink_domain": b.source_domain,
            "links_to": b.target_url,
            "method": method,
            "status": ("awaiting approval" if method == "form submission" and b.status == "pending"
                       else b.status),
            "dofollow": "" if b.is_dofollow is None else ("yes" if b.is_dofollow else "no"),
            "rel": b.rel or "",
            "anchor": b.anchor_found or "",
            "http_status": b.http_status or "",
            "first_seen_live": _iso(b.first_seen_live),
            "last_checked": _iso(b.last_checked),
            "notes": b.notes or "",
        })
    report = out_dir / "backlinks_report.csv"
    # utf-8-sig: Excel then shows non-English anchors correctly
    with report.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=REPORT_COLUMNS)
        w.writeheader()
        w.writerows(rows)

    # one line per site: what most people open first
    per_site: dict[str, dict] = {}
    for r in rows:
        a = per_site.setdefault(r["your_site"], {"live": 0, "dofollow": 0, "awaiting": 0, "domains": set()})
        if r["status"] == "live":
            a["live"] += 1
            a["domains"].add(r["backlink_domain"])
            a["dofollow"] += r["dofollow"] == "yes"
        elif r["status"] == "awaiting approval":
            a["awaiting"] += 1
    summary_path = out_dir / "backlinks_summary_by_site.csv"
    with summary_path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(SUMMARY_COLUMNS)
        for site, a in sorted(per_site.items(), key=lambda kv: (-kv[1]["live"], kv[0])):
            w.writerow([site, product.get(site, ""), a["live"], a["dofollow"], len(a["domains"]),
                        a["awaiting"]])

    attempts = []
    for sub in session.execute(select(Submission).order_by(Submission.target_site_id, Submission.id)).scalars():
        attempts.append({
            "your_site": sites.get(sub.target_site_id, sub.target_site_id),
            "submit_page": sub.submit_url,
            "status": sub.status,
            "detail": (sub.detail or "")[:300],
            "http_status": sub.http_status or "",
            "attempted_at": _iso(sub.attempted_at),
        })
    attempts_path = out_dir / "submission_attempts.csv"
    with attempts_path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=ATTEMPT_COLUMNS)
        w.writeheader()
        w.writerows(attempts)

    live = sum(1 for r in rows if r["status"] == "live")
    awaiting = sum(1 for r in rows if r["status"] == "awaiting approval")
    return {
        "report": str(report),
        "attempts": str(attempts_path),
        "summary": str(summary_path),
        "backlinks": len(rows),
        "live": live,
        "dofollow_live": sum(1 for r in rows if r["status"] == "live" and r["dofollow"] == "yes"),
        "awaiting_approval": awaiting,
        "submission_attempts": len(attempts),
    }
