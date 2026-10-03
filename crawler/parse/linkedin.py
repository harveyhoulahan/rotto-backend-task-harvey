"""LinkedIn guest API parsers: seeMoreJobPostings search fragments and jobPosting/{id} fragments."""
from __future__ import annotations

import re
from datetime import UTC, datetime

from bs4 import BeautifulSoup

from .common import (
    clean_text,
    html_to_text,
    normalise_work_type,
    parse_posted_at,
    parse_salary,
)

SOURCE = "linkedin"
_URN = re.compile(r"urn:li:jobPosting:(\d+)")
_VIEW_ID = re.compile(r"/jobs/view/(?:[^/?#]*-)?(\d{6,})")
CLOSED = re.compile(r"no longer accepting applications|applications are no longer being accepted|"
                    r"this job is no longer available|job posting has expired", re.I)


def job_url(jid: str) -> str:
    return f"https://www.linkedin.com/jobs/view/{jid}/"


def _id_from_card(card) -> str | None:
    for attr in ("data-entity-urn", "data-id"):
        v = card.get(attr)
        if v:
            m = _URN.search(v) or re.search(r"(\d{6,})", v)
            if m:
                return m.group(1)
    for a in card.find_all("a", href=True):
        m = _VIEW_ID.search(a["href"])
        if m:
            return m.group(1)
    return None


def parse_search(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "lxml")
    cards = soup.select("div.base-card, div.job-search-card, li > div[data-entity-urn]") or soup.select("li")
    out: dict[str, dict] = {}
    for card in cards:
        jid = _id_from_card(card)
        if not jid or jid in out:
            continue
        title_el = card.select_one("h3.base-search-card__title, h3")
        title = clean_text(title_el.get_text(" ")) if title_el else None
        if not title:
            continue
        comp_el = card.select_one("h4.base-search-card__subtitle, a.hidden-nested-link, .job-search-card__company-name")
        loc_el = card.select_one("span.job-search-card__location")
        time_el = card.select_one("time")
        logo_el = card.select_one("img.artdeco-entity-image, img")
        sal_el = card.select_one(".job-search-card__salary-info")
        job = {
            "source": SOURCE, "source_job_id": jid, "url": job_url(jid), "title": title,
            "company": clean_text(comp_el.get_text(" ")) if comp_el else None,
            "location": clean_text(loc_el.get_text(" ")) if loc_el else None,
            "company_logo_url": (logo_el.get("data-delayed-url") or logo_el.get("data-ghost-url") or logo_el.get("src"))
            if logo_el else None,
            "_posted_text": (time_el.get("datetime") or clean_text(time_el.get_text(" "))) if time_el else None,
        }
        if job["company_logo_url"] and job["company_logo_url"].startswith("data:"):
            job["company_logo_url"] = None
        if time_el is not None and time_el.get("datetime"):
            job["posted_at"] = parse_posted_at(time_el["datetime"], datetime.now(UTC))
            job["_posted_exact"] = job["posted_at"] is not None
        if sal_el:
            lo, hi, per = parse_salary(sal_el.get_text(" "))
            job.update(salary_min=lo, salary_max=hi, salary_period=per)
        out[jid] = job
    return list(out.values())


def parse_posting(html: str, jid: str, now: datetime) -> dict:
    """-> {"status": "ok", "job": {...}} | {"status": "removed", "evidence"} | {"status": "unknown"}"""
    soup = BeautifulSoup(html, "lxml")
    if soup.select_one("figure.closed-job, .closed-job") or CLOSED.search(soup.get_text(" ", strip=True)[:3000]):
        return {"status": "removed", "evidence": "linkedin posting: no longer accepting applications"}
    desc_el = None
    for sel in ("div.show-more-less-html__markup", "div.description__text", "section.description"):
        desc_el = soup.select_one(sel)
        if desc_el is not None:
            break
    description = html_to_text(str(desc_el)) if desc_el else None
    if description:
        description = re.sub(r"\n?\s*Show (?:more|less)\s*$", "", description).strip() or None
    criteria: dict[str, str] = {}
    for li in soup.select("li.description__job-criteria-item"):
        h = li.select_one("h3")
        v = li.select_one("span")
        if h and v:
            criteria[clean_text(h.get_text(" ")).lower()] = clean_text(v.get_text(" "))
    title_el = soup.select_one("h2.top-card-layout__title, h1.top-card-layout__title, h2.topcard__title, h1")
    comp_el = soup.select_one("a.topcard__org-name-link, span.topcard__flavor a, .topcard__org-name-link, "
                              "span.topcard__flavor")
    loc_el = soup.select_one("span.topcard__flavor--bullet")
    sal_el = soup.select_one("div.compensation__salary, .salary.compensation__salary, .compensation__salary")
    posted_el = soup.select_one("span.posted-time-ago__text, .posted-time-ago__text")
    logo_el = soup.select_one("img.artdeco-entity-image, .top-card-layout__card img, img.topcard__org-logo-image")
    job = {
        "source": SOURCE, "source_job_id": jid, "url": job_url(jid),
        "title": clean_text(title_el.get_text(" ")) if title_el else None,
        "company": clean_text(comp_el.get_text(" ")) if comp_el else None,
        "location": clean_text(loc_el.get_text(" ")) if loc_el else None,
        "work_type": normalise_work_type(criteria.get("employment type")),
        "description": description,
        "_criteria": criteria,
        "_posted_text": clean_text(posted_el.get_text(" ")) if posted_el else None,
    }
    if job["_posted_text"]:
        job["posted_at"] = parse_posted_at(job["_posted_text"], now)
    if logo_el:
        logo = logo_el.get("data-delayed-url") or logo_el.get("data-ghost-url") or logo_el.get("src")
        job["company_logo_url"] = None if (not logo or logo.startswith("data:")) else logo
    if sal_el:
        lo, hi, per = parse_salary(sal_el.get_text(" "))
        job.update(salary_min=lo, salary_max=hi, salary_period=per)
    if not description or not job["title"]:
        return {"status": "unknown"}
    return {"status": "ok", "job": job}
