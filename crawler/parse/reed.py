"""Reed parsers: list pages via __NEXT_DATA__ searchResults; details from the job JSON the site itself loads
(api.reed.co.uk anonymous consolidated endpoint, ~5 KB) or, as a fallback, the job page (~113 KB)."""
from __future__ import annotations

import json
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation

from bs4 import BeautifulSoup

from .common import (
    clean_text,
    html_to_text,
    normalise_work_type,
    parse_posted_at,
    parse_salary,
)

SOURCE = "reed"
BASE = "https://www.reed.co.uk"
_JOB_HREF = re.compile(r"^(?:https?://www\.reed\.co\.uk)?/jobs/([a-z0-9-]+)/(\d{2,10})(?:[/?#]|$)", re.I)
EXPIRED = re.compile(r"this job has (?:now )?expired|job (?:is )?no longer available|has been removed|"
                     r"no longer accepting applications|this vacancy has closed|job has been filled", re.I)


def job_url(slug: str, jid: str) -> str:
    return f"{BASE}/jobs/{slug}/{jid}"


def _next_data(soup: BeautifulSoup) -> dict | None:
    node = soup.select_one("script#__NEXT_DATA__")
    if not node:
        return None
    try:
        return json.loads(node.string or node.get_text())
    except (json.JSONDecodeError, TypeError):
        return None


def search_results(html: str) -> dict:
    """{"count": total matching jobs, "cards": [...]} from a list page."""
    soup = BeautifulSoup(html, "lxml")
    data = _next_data(soup)
    sr = (((data or {}).get("props") or {}).get("pageProps") or {}).get("searchResults") or {}
    cards: dict[str, dict] = {}
    for j in (sr.get("promotedJobs") or []) + (sr.get("jobs") or []):
        jd = j.get("jobDetail") or {}
        jid, title, path = jd.get("jobId"), clean_text(jd.get("jobTitle")), j.get("url")
        if not jid or not title or not path:
            continue
        logo = j.get("logoImage")
        cards[str(jid)] = {
            "source": SOURCE, "source_job_id": str(jid), "url": BASE + path.split("?")[0], "title": title,
            "location": clean_text(jd.get("displayLocationName")),
            "_logo": (BASE + logo if logo and logo.startswith("/") else logo) or None,
            "_expiry": jd.get("expiryDate"), "_created": jd.get("dateCreated"),
            "_working_option": jd.get("workingOption"), "_eligible_uk_only": jd.get("eligibleUkOnly"),
        }
    if not cards:
        for a in soup.find_all("a", href=True):
            m = _JOB_HREF.match(a["href"])
            title = clean_text(a.get_text(" ")) if m else None
            if m and title and len(title) > 2 and m.group(2) not in cards:
                cards[m.group(2)] = {"source": SOURCE, "source_job_id": m.group(2),
                                     "url": job_url(m.group(1), m.group(2)), "title": title}
    return {"count": sr.get("count"), "cards": list(cards.values())}


def parse_list(html: str) -> list[dict]:
    return search_results(html)["cards"]


def _jsonld_jobposting(soup: BeautifulSoup) -> dict | None:
    for s in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(s.string or s.get_text() or "")
        except (json.JSONDecodeError, TypeError):
            continue
        items = data if isinstance(data, list) else [data]
        for d in items:
            if isinstance(d, dict) and d.get("@graph"):
                items.extend(x for x in d["@graph"] if isinstance(x, dict))
            if isinstance(d, dict) and d.get("@type") == "JobPosting":
                return d
    return None


def _salary_from_jsonld(bs) -> tuple[Decimal | None, Decimal | None, str | None]:
    if not isinstance(bs, dict):
        return None, None, None
    val = bs.get("value") if isinstance(bs.get("value"), dict) else bs
    unit = (val.get("unitText") or bs.get("unitText") or "").upper()
    period = {"YEAR": "year", "DAY": "day", "HOUR": "hour"}.get(unit)
    lo, hi = val.get("minValue"), val.get("maxValue")
    if lo is None and hi is None and val.get("value") is not None:
        lo = hi = val.get("value")
    try:
        lo = Decimal(str(lo)) if lo not in (None, "") else None
        hi = Decimal(str(hi)) if hi not in (None, "") else None
    except InvalidOperation:
        return None, None, None
    if lo is not None and hi is not None and lo > hi:
        lo, hi = hi, lo
    if not lo and not hi:
        return None, None, None
    return lo, hi, period


def _job_details(soup: BeautifulSoup) -> dict | None:
    data = _next_data(soup)
    props = ((data or {}).get("props") or {}).get("pageProps") or {}
    jd = (props.get("consolidatedJobDetails") or {}).get("jobDetails")
    return jd if isinstance(jd, dict) and jd.get("title") else None


API = "https://api.reed.co.uk/api-bff-jobseeker-jobs/job/consolidated/{}/anonymous/"
API_QUERY = ("?includeGaTags=false&includeProfileDetails=false&includeSimilarSearches=false&includeSimilarJobs=false"
             "&includeRecommendedCourses=false&includeHiddenJobs=false&shortlistedJobsCount=0")
LOGO = "https://resources.reed.co.uk/profileimages/logos/thumbs/{}?w=384&q=75"


def api_url(job_id: str) -> str:
    return API.format(job_id) + API_QUERY


def _shown_location(loc: dict) -> str | None:
    """Town and county as the page header shows them: "Brighton, East Sussex"; the county is left out when the
    town name already contains it ("West London", "Bedfordshire")."""
    town, county = clean_text(loc.get("locationName")), clean_text(loc.get("countyName"))
    if town and county and county.lower() not in town.lower():
        return f"{town}, {county}"
    return town or county


def parse_api(text: str, url: str, now: datetime) -> dict:
    """Detail from the consolidated job JSON. -> {"status": "ok", "job"} | {"status": "removed", ...} | unknown"""
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return {"status": "unknown"}
    jd = ((data or {}).get("result") or {}).get("jobDetails") if isinstance(data, dict) else None
    if not isinstance(jd, dict) or not jd.get("title"):
        return {"status": "unknown"}
    return _detail_from_job_details(jd, None, url, now)


def _detail_from_job_details(jd: dict, soup: BeautifulSoup | None, url: str, now: datetime) -> dict:
    if jd.get("isLive") is False or jd.get("isSuspended"):
        return {"status": "removed", "evidence": "reed job data: not live"}
    sal = jd.get("jobSalary") or {}
    shown = clean_text(sal.get("displaySalary")) or ""
    lo, hi, per = parse_salary(shown)
    if (lo is not None or hi is not None) and per is None:
        unit = ((sal.get("type") or {}).get("name") or "").lower()
        per = {"per annum": "year", "per day": "day", "per hour": "hour"}.get(unit)
    loc = jd.get("jobLocation") or {}
    contract = ((jd.get("jobContractType") or {}).get("name") or "")
    hours = jd.get("jobEmploymentHours") or {}
    hours_text = " ".join(t for t, on in (("full-time", hours.get("isFullTime")),
                                          ("part-time", hours.get("isPartTime"))) if on)
    owner = jd.get("jobOwner") or {}
    if soup is not None:
        meta_root = soup.select_one('[data-qa="job-details-header"] [data-qa="job-metadata"], [data-qa="job-metadata"]')
        loc_node = meta_root.select_one('[data-qa="job-metadata-location"]') if meta_root else None
        shown_location = clean_text(loc_node.get_text(" ")) if loc_node else None
        posted_by = soup.select_one('[data-qa="job-posted-by"]')
        poster = clean_text(posted_by.get_text(" ")).partition(" by ")[2] if posted_by else None
        logo_node = soup.select_one('[data-qa="company-logo-image"] img, img[data-qa="company-logo-image"]')
        logo = (logo_node.get("src") or logo_node.get("data-src")) if logo_node else None
    else:
        shown_location = _shown_location(loc)
        poster = owner.get("ouName")
        image = owner.get("ouLogoImage")
        logo = LOGO.format(image) if image else None
    description = html_to_text(jd.get("description") or "")
    job = {
        "source": SOURCE, "source_job_id": str(jd.get("id")), "url": url.split("?")[0],
        "title": clean_text(jd.get("title")),
        "company": clean_text(owner.get("profileName")) or clean_text(poster) or None,
        "company_logo_url": (BASE + logo if logo and logo.startswith("/") else logo) or None,
        "location": shown_location or _shown_location(loc) or ("Remote" if loc.get("isRemoteJob") else None),
        "work_type": normalise_work_type(contract, hours_text),
        "salary_min": lo, "salary_max": hi, "salary_period": per,
        "posted_at": parse_posted_at(jd.get("displayDate"), now) or parse_posted_at(jd.get("createdDate"), now),
        "description": description,
        "_remote": bool(loc.get("isRemoteJob")) or (loc.get("inferredJobLocationType") == "remote"),
        "_country": loc.get("countryCode"),
        "_valid_through": jd.get("expiryDate"),
    }
    if not job["title"] or not description:
        return {"status": "unknown"}
    return {"status": "ok", "job": job}


def parse_detail(html: str, url: str, now: datetime) -> dict:
    """-> {"status": "ok", "job"} | {"status": "removed", "evidence"} | {"status": "unknown"}"""
    soup = BeautifulSoup(html, "lxml")
    jd = _job_details(soup)
    if jd is not None:
        return _detail_from_job_details(jd, soup, url, now)
    ld = _jsonld_jobposting(soup)
    head = soup.get_text(" ", strip=True)[:4000]
    if ld is None:
        if EXPIRED.search(head):
            return {"status": "removed", "evidence": "reed detail page: job expired"}
        return {"status": "unknown"}
    m = _JOB_HREF.match(url.replace(BASE, ""))
    ident = ld.get("identifier") if isinstance(ld.get("identifier"), dict) else {}
    jid = m.group(2) if m else str(ident.get("value") or "")
    org = ld.get("hiringOrganization") if isinstance(ld.get("hiringOrganization"), dict) else {}
    loc = ld.get("jobLocation")
    if isinstance(loc, list):
        loc = loc[0] if loc else {}
    addr = (loc or {}).get("address") if isinstance(loc, dict) else {}
    addr = addr if isinstance(addr, dict) else {}
    meta_root = soup.select_one('[data-qa="job-details-header"] [data-qa="job-metadata"], [data-qa="job-metadata"]')
    meta = [clean_text(li.get_text(" ")) for li in meta_root.select("li")] if meta_root else []
    loc_node = meta_root.select_one('[data-qa="job-metadata-location"]') if meta_root else None
    location = clean_text(loc_node.get_text(" ")) if loc_node else None
    if not location:
        location = clean_text(", ".join(p for p in (addr.get("addressLocality"), addr.get("addressRegion")) if p))
    remote = str(ld.get("jobLocationType") or "").upper() == "TELECOMMUTE"
    lo, hi, per = _salary_from_jsonld(ld.get("baseSalary"))
    sal_node = meta_root.select_one('[data-qa="job-metadata-salary"]') if meta_root else None
    if lo is None and hi is None and sal_node:
        lo, hi, per = parse_salary(sal_node.get_text(" "))
    posted_by = soup.select_one('[data-qa="job-posted-by"]')
    posted_text, poster = None, None
    if posted_by:
        txt = clean_text(posted_by.get_text(" ")) or ""
        posted_text, _, poster = txt.partition(" by ")
    et = ld.get("employmentType")
    et = " ".join(et) if isinstance(et, list) else et
    logo_node = soup.select_one('[data-qa="company-logo-image"] img, img[data-qa="company-logo-image"]')
    logo = (logo_node.get("src") or logo_node.get("data-src")) if logo_node else None
    if isinstance(org.get("logo"), str):
        logo = logo or org["logo"]
    description = html_to_text(ld.get("description") or "")
    if not description:
        node = soup.select_one('[data-qa="job-description"], [itemprop="description"]')
        description = html_to_text(str(node)) if node else None
    job = {
        "source": SOURCE, "source_job_id": jid, "url": url.split("?")[0],
        "title": clean_text(ld.get("title")),
        "company": (clean_text(org.get("name")) if org else None) or clean_text(poster),
        "company_logo_url": (BASE + logo if logo and logo.startswith("/") else logo) or None,
        "location": location or ("Remote" if remote else None),
        "work_type": normalise_work_type(*(m for m in meta if m), et),
        "salary_min": lo, "salary_max": hi, "salary_period": per,
        "posted_at": parse_posted_at(posted_text, now) or parse_posted_at(ld.get("datePosted"), now),
        "description": description,
        "_remote": remote or any("remote" in (m or "").lower() for m in meta),
        "_country": addr.get("addressCountry") if isinstance(addr.get("addressCountry"), str) else None,
        "_valid_through": ld.get("validThrough"),
    }
    if not job["title"] or not description:
        return {"status": "removed", "evidence": "reed detail page: job expired"} if EXPIRED.search(head) \
            else {"status": "unknown"}
    return {"status": "ok", "job": job}
