"""Indeed UK parsers: mosaic-provider-jobcards JSON on search pages, _initialData JSON on viewjob pages."""
from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import datetime
from decimal import Decimal
from typing import Any

from bs4 import BeautifulSoup

from .common import (
    clean_text,
    epoch_ms_to_dt,
    html_to_text,
    normalise_work_type,
    parse_posted_at,
    parse_salary,
)

SOURCE = "indeed"
BASE = "https://uk.indeed.com"
_MOSAIC = re.compile(r'window\.mosaic\.providerData\["mosaic-provider-jobcards"\]\s*=\s*', re.S)
_INITIAL = re.compile(r"window\._initialData\s*=\s*", re.S)
EXPIRED = re.compile(r"This job has expired on Indeed|job has expired|no longer available on Indeed|"
                     r"This job posting has expired", re.I)


def job_url(jk: str) -> str:
    return f"{BASE}/viewjob?jk={jk}"


def _json_after(html: str, rx: re.Pattern) -> Any | None:
    m = rx.search(html)
    if not m:
        return None
    start = m.end()
    try:
        obj, _ = json.JSONDecoder().raw_decode(html, start)
        return obj
    except json.JSONDecodeError:
        return None


def _walk(obj: Any) -> Iterator[tuple[str, Any]]:
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k, v
            yield from _walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v)


def _find(obj: Any, *keys: str) -> Any:
    for k, v in _walk(obj):
        if k in keys and v not in (None, "", [], {}):
            return v
    return None


def _salary_from_extracted(ex: dict | None) -> tuple[Decimal | None, Decimal | None, str | None]:
    if not isinstance(ex, dict):
        return None, None, None
    lo, hi = ex.get("min"), ex.get("max")
    t = str(ex.get("type") or "").lower()
    period = {"yearly": "year", "annual": "year", "year": "year", "daily": "day", "day": "day",
              "hourly": "hour", "hour": "hour"}.get(t.lower().rstrip("s"))
    try:
        lo = Decimal(str(lo)) if lo not in (None, "") else None
        hi = Decimal(str(hi)) if hi not in (None, "") else None
    except Exception:
        return None, None, None
    lo = lo if lo is not None and lo > 0 else None
    hi = hi if hi is not None and hi > 0 else None
    if lo is None and hi is None:
        return None, None, None
    return lo, hi, period


_FOOTER_TYPE = re.compile(r"(?:^|\n)Job Types?:\s*([^\n]+)", re.I)
_FOOTER_PAY = re.compile(r"(?:^|\n)(?:Pay|Salary):\s*([^\n]+)", re.I)


def footer_fields(description: str | None) -> dict:
    """Indeed appends the employer's structured 'Job Type:' and 'Pay:' lines to hosted descriptions; use them
    only to fill fields the card left empty."""
    out: dict = {}
    if not description:
        return out
    m = _FOOTER_TYPE.search(description)
    if m:
        out["work_type"] = normalise_work_type(*re.split(r"[,/|]| or ", m.group(1)))
    m = _FOOTER_PAY.search(description)
    if m:
        lo, hi, per = parse_salary(m.group(1))
        if lo is not None or hi is not None:
            out.update(salary_min=lo, salary_max=hi, salary_period=per)
    return out


def parse_search(html: str, now: datetime) -> list[dict]:
    data = _json_after(html, _MOSAIC)
    results = None
    if data:
        results = _find(data, "results")
    out: dict[str, dict] = {}
    if isinstance(results, list):
        for r in results:
            if not isinstance(r, dict):
                continue
            jk = r.get("jobkey")
            title = clean_text(r.get("title") or r.get("displayTitle"))
            if not jk or not title:
                continue
            lo, hi, per = _salary_from_extracted(r.get("extractedSalary"))
            snippet = (r.get("salarySnippet") or {}).get("text") if isinstance(r.get("salarySnippet"), dict) else None
            if lo is None and hi is None and snippet:
                lo, hi, per = parse_salary(snippet)
            branding = r.get("companyBrandingAttributes") if isinstance(r.get("companyBrandingAttributes"), dict) else {}
            posted = epoch_ms_to_dt(r.get("pubDate")) or parse_posted_at(r.get("formattedRelativeTime"), now)
            taxo = {t.get("label"): [a.get("label") for a in t.get("attributes") or []]
                    for t in r.get("taxonomyAttributes") or [] if isinstance(t, dict)}
            job_types = list(r.get("jobTypes") or []) + taxo.get("job-types", []) + taxo.get("job-types-cc", [])
            job = {
                "source": SOURCE, "source_job_id": jk, "url": job_url(jk), "title": title,
                "company": clean_text(r.get("company") or r.get("truncatedCompany")) or None,
                "location": clean_text(r.get("formattedLocation") or r.get("jobLocationCity")) or None,
                "company_logo_url": branding.get("logoUrl") or None,
                "work_type": normalise_work_type(*job_types) if job_types else None,
                "salary_min": lo, "salary_max": hi, "salary_period": per,
                "posted_at": posted,
                "_remote": bool(r.get("remoteLocation")) or any("remote" in (x or "").lower() for x in taxo.get("remote", [])),
                "_expired": bool(r.get("expired")),
                "_country": r.get("country") if isinstance(r.get("country"), str) else None,
                "_snippet": html_to_text(r.get("snippet") or ""),
            }
            out[jk] = job
        return list(out.values())
    soup = BeautifulSoup(html, "lxml")
    for a in soup.select("a[data-jk]"):
        jk = a.get("data-jk")
        title = clean_text(a.get_text(" "))
        if not jk or not title or jk in out:
            continue
        card = a
        for _ in range(8):
            if card.parent is None or "job_seen_beacon" in (card.get("class") or []) or card.name == "li":
                break
            card = card.parent
        comp = card.select_one('[data-testid="company-name"]')
        loc = card.select_one('[data-testid="text-location"]')
        date = card.select_one('[data-testid="myJobsStateDate"], span.date')
        sal = card.select_one('[class*="salary"]')
        job = {"source": SOURCE, "source_job_id": jk, "url": job_url(jk), "title": title,
               "company": clean_text(comp.get_text(" ")) if comp else None,
               "location": clean_text(loc.get_text(" ")) if loc else None,
               "posted_at": parse_posted_at(clean_text(date.get_text(" ")), now) if date else None}
        if sal:
            job["salary_min"], job["salary_max"], job["salary_period"] = parse_salary(sal.get_text(" "))
        out[jk] = job
    return list(out.values())


def parse_jobdescs(text: str) -> dict[str, str | None]:
    """rpc/jobdescs?jks=a,b,c -> {jobkey: plain-text description}; keys the board omitted are absent."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: html_to_text(v) for k, v in data.items() if isinstance(v, str)}


def parse_embedded(html: str, jk: str, now: datetime) -> dict:
    """Detail of the job opened in the two-pane search page (jobs?...&vjk=jk), from window._initialData."""
    data = _json_after(html, _INITIAL)
    if not data:
        return {"status": "unknown"}
    if str(data.get("autoOpenTwoPaneJobKey") or "") != jk:
        return {"status": "unknown"}
    body = (data.get("autoOpenTwoPaneViewjobResponse") or {}).get("body") or {}
    jim = (body.get("jobInfoWrapperModel") or {}).get("jobInfoModel") or {}
    if jim.get("showExpiredHeader") or jim.get("expiredJobMetadataModel"):
        return {"status": "removed", "evidence": "indeed two-pane detail: expired header"}
    hdr = jim.get("jobInfoHeaderModel") or {}
    description = html_to_text(jim.get("sanitizedJobDescription") or "")
    title = clean_text(hdr.get("jobTitle"))
    if not description or not title:
        return {"status": "unknown"}
    jt = hdr.get("jobTypes") or [(jim.get("jobMetadataHeaderModel") or {}).get("jobType")]
    jt = [x.get("label") if isinstance(x, dict) else x for x in jt if x]
    lo, hi, per = _salary_from_extracted({"min": hdr.get("salaryMin"), "max": hdr.get("salaryMax"),
                                          "type": hdr.get("salaryType")})
    if lo is None and hi is None:
        sal = body.get("salaryInfoModel") or {}
        lo, hi, per = _salary_from_extracted({"min": sal.get("salaryMin"), "max": sal.get("salaryMax"),
                                              "type": sal.get("salaryType")})
    logo = (hdr.get("companyImagesModel") or {}).get("logoUrl")
    pub = body.get("datePublished")
    job = {
        "source": SOURCE, "source_job_id": jk, "url": job_url(jk), "title": title,
        "company": clean_text(hdr.get("companyName")) or None,
        "location": clean_text(hdr.get("formattedLocation")) or None,
        "company_logo_url": logo if isinstance(logo, str) and logo else None,
        "work_type": normalise_work_type(*jt) if jt else None,
        "salary_min": lo, "salary_max": hi, "salary_period": per,
        "posted_at": epoch_ms_to_dt(pub) if isinstance(pub, (int, float)) else parse_posted_at(
            pub if isinstance(pub, str) else None, now),
        "description": description,
        "_remote": bool(hdr.get("remoteLocation")),
    }
    return {"status": "ok", "job": job}


def parse_viewjob(html: str, jk: str, now: datetime) -> dict:
    """-> {"status": "ok", "job"} | {"status": "removed", "evidence"} | {"status": "unknown"}"""
    head = html[:300_000]
    if EXPIRED.search(head):
        return {"status": "removed", "evidence": "indeed viewjob: this job has expired"}
    data = _json_after(html, _INITIAL)
    job: dict[str, Any] = {"source": SOURCE, "source_job_id": jk, "url": job_url(jk)}
    description = None
    if data:
        desc_html = _find(data, "sanitizedJobDescription", "jobDescriptionText", "description")
        if isinstance(desc_html, dict):
            desc_html = desc_html.get("content") or desc_html.get("text")
        if isinstance(desc_html, str) and len(desc_html) > 50:
            description = html_to_text(desc_html)
        job["title"] = clean_text(_find(data, "jobTitle", "title"))
        job["company"] = clean_text(_find(data, "companyName", "sourceEmployerName"))
        job["location"] = clean_text(_find(data, "formattedLocation", "jobLocation"))
        logo = _find(data, "logoUrl", "companyLogoUrl")
        job["company_logo_url"] = logo if isinstance(logo, str) else None
        jt = _find(data, "jobTypes", "jobType")
        if isinstance(jt, list):
            jt = [x.get("label") if isinstance(x, dict) else str(x) for x in jt]
            job["work_type"] = normalise_work_type(*jt)
        elif isinstance(jt, str):
            job["work_type"] = normalise_work_type(jt)
        ex = _find(data, "extractedSalary")
        lo, hi, per = _salary_from_extracted(ex if isinstance(ex, dict) else None)
        if lo is None and hi is None:
            st = _find(data, "salaryText", "formattedSalary")
            if isinstance(st, str):
                lo, hi, per = parse_salary(st)
        job.update(salary_min=lo, salary_max=hi, salary_period=per)
        pub = _find(data, "pubDate", "datePublished")
        job["posted_at"] = epoch_ms_to_dt(pub) if isinstance(pub, (int, float)) else parse_posted_at(
            pub if isinstance(pub, str) else None, now)
        if _find(data, "expired") is True:
            return {"status": "removed", "evidence": "indeed viewjob: expired flag"}
    soup = BeautifulSoup(html, "lxml")
    if not description:
        node = soup.select_one("#jobDescriptionText, .jobsearch-JobComponent-description")
        description = html_to_text(str(node)) if node else None
    if not job.get("title"):
        t = soup.select_one("h1.jobsearch-JobInfoHeader-title, h1")
        job["title"] = clean_text(t.get_text(" ")) if t else None
    if not job.get("company"):
        c = soup.select_one('[data-company-name="true"], [data-testid="inlineHeader-companyName"]')
        job["company"] = clean_text(c.get_text(" ")) if c else None
    if not job.get("location"):
        loc_el = soup.select_one('[data-testid="inlineHeader-companyLocation"], [data-testid="job-location"]')
        job["location"] = clean_text(loc_el.get_text(" ")) if loc_el else None
    job["description"] = description
    if not description or not job.get("title"):
        return {"status": "unknown"}
    return {"status": "ok", "job": job}
