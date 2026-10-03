#!/usr/bin/env python3
"""
Budgeted live probe of the three target boards through the assessment proxy.

Reads the proxy from PROXY_URL, or PROXY_HOST / PROXY_PORT / PROXY_USERNAME /
PROXY_PASSWORD. Credentials are never printed, never written to any file, and
are stripped from exception text before it is logged.

Hard cap: --max-per-board requests per board (default 40). Every request,
including failures and budget skips, is appended to probe/requests.jsonl.
Response bodies go to probe/bodies/ (gitignored) for manual inspection.

Usage:
    python probe.py                       # all three boards
    python probe.py --boards reed,linkedin
    python probe.py --dry-run             # print the plan, make no requests
    python probe.py --limit 1             # smoke test: 1 request per board

Does NOT call apis.indeed.com/graphql.
"""
import argparse
import hashlib
import json
import os
import random
import re
import string
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlencode, quote

HERE = os.path.dirname(os.path.abspath(__file__))
BODIES = os.path.join(HERE, "bodies")
LOG = os.path.join(HERE, "requests.jsonl")
SUMMARY = os.path.join(HERE, "summary.json")

UA_CHROME = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
UK_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
    "Upgrade-Insecure-Requests": "1",
}

MARKERS = {
    # bot protection
    "cf_just_a_moment": r"Just a moment",
    "cf_challenge": r"cf-chl|challenge-platform|_cf_chl_opt|cf_chl_",
    "captcha": r"hcaptcha|recaptcha|captcha",
    "access_denied": r"Access Denied|access denied",
    "indeed_verification": r"Additional Verification Required|verify you are human",
    "li_authwall": r"authwall|/login\?|sign in to view|Join now",
    # data presence
    "jsonld": r'type="application/ld\+json"',
    "jsonld_jobposting": r'"@type"\s*:\s*"JobPosting"',
    "next_data": r'id="__NEXT_DATA__"',
    "initial_state": r"__INITIAL_STATE__|__PRELOADED_STATE__|window\.__data",
    "indeed_mosaic_jobcards": r'mosaic-provider-jobcards',
    "indeed_initialData": r"_initialData",
    "indeed_jobDescriptionText": r'id="jobDescriptionText"',
    "li_base_card": r"base-card|base-search-card",
    "li_entity_urn": r"urn:li:jobPosting:\d+",
    "li_description_markup": r"show-more-less-html__markup",
    "li_criteria": r"description__job-criteria-item",
    "li_salary": r"compensation__salary",
    "li_logo": r"artdeco-entity-image",
    "li_posted": r"posted-time-ago__text",
    # removal evidence
    "closed_phrase": r"no longer accepting applications|This job has expired|job has expired|"
                     r"no longer available|position has been filled|This job is no longer advertised",
    "reed_expired": r"expired|no longer available|has been removed",
}

COUNTS = {"reed": 0, "linkedin": 0, "indeed": 0}
RECORDS = []
SECRETS = []  # strings to redact from any logged text


def redact(text):
    s = str(text)
    for sec in SECRETS:
        if sec:
            s = s.replace(sec, "***")
    return s


def load_proxy():
    """Return dict(scheme, host, port, user, pw) or None. Never logs values."""
    url = os.getenv("PROXY_URL")
    if url:
        p = urlsplit(url if "://" in url else "http://" + url)
        cfg = {"scheme": p.scheme or "http", "host": p.hostname, "port": p.port or 7777,
               "user": p.username or os.getenv("PROXY_USERNAME"),
               "pw": p.password or os.getenv("PROXY_PASSWORD")}
    else:
        host = os.getenv("PROXY_HOST")
        if not host:
            return None
        cfg = {"scheme": "http", "host": host, "port": int(os.getenv("PROXY_PORT", "7777")),
               "user": os.getenv("PROXY_USERNAME"), "pw": os.getenv("PROXY_PASSWORD")}
    if not (cfg["host"] and cfg["user"] and cfg["pw"]):
        return None
    SECRETS.extend([cfg["pw"], cfg["user"]])
    return cfg


def proxy_url(cfg, sessid=None):
    """Oxylabs residential: sticky sessions append -sessid-<tag> to the username."""
    user = cfg["user"] + (f"-sessid-{sessid}" if sessid else "")
    return f"{cfg['scheme']}://{quote(user, safe='')}:{quote(cfg['pw'], safe='')}@{cfg['host']}:{cfg['port']}"


def new_sessid():
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=10))


def scan_markers(body):
    found = {}
    for name, pat in MARKERS.items():
        n = len(re.findall(pat, body, flags=re.IGNORECASE))
        if n:
            found[name] = n
    return found


def body_path(board, label):
    safe = re.sub(r"[^a-z0-9_-]+", "_", label.lower())[:60]
    return os.path.join(BODIES, f"{board}_{safe}.html")


def fetch(cfg, board, label, url, mode="cffi", impersonate="chrome", sessid=None,
          headers=None, session=None, max_per_board=40, timeout=30, dry=False):
    """One logged request. mode: 'requests' (plain python-requests) or 'cffi' (curl_cffi)."""
    rec = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "board": board, "label": label, "url": url, "mode": mode,
        "impersonate": impersonate if mode == "cffi" else None,
        "sticky": bool(sessid),
        "session_tag": hashlib.sha1(sessid.encode()).hexdigest()[:8] if sessid else None,
        "status": None, "bytes": 0, "latency_ms": None, "error": None,
        "content_type": None, "cf_ray": None, "cf_mitigated": None, "server": None,
        "set_cookie_names": [], "final_url": None, "markers": {}, "body_file": None,
    }
    if dry:
        rec["status"] = "DRY"
        RECORDS.append(rec)
        print(f"  [dry] {board:8s} {mode:8s} {'sticky' if sessid else 'fresh ':6s} {label:28s} {url}")
        return rec, ""
    if COUNTS[board] >= max_per_board:
        rec["error"] = "skipped_budget"
        RECORDS.append(rec)
        _append_log(rec)
        return rec, ""
    COUNTS[board] += 1

    hdrs = dict(UK_HEADERS)
    if mode == "requests":
        hdrs["User-Agent"] = UA_CHROME
    if headers:
        hdrs.update(headers)
    purl = proxy_url(cfg, sessid)
    proxies = {"http": purl, "https": purl}

    t0 = time.perf_counter()
    body = ""
    try:
        if mode == "requests":
            import requests
            r = (session or requests).get(url, headers=hdrs, proxies=proxies, timeout=timeout,
                                          allow_redirects=True)
        else:
            from curl_cffi import requests as cr
            if session is not None:
                r = session.get(url, headers=hdrs, proxies=proxies, timeout=timeout,
                                allow_redirects=True)
            else:
                r = cr.get(url, headers=hdrs, proxies=proxies, timeout=timeout,
                           impersonate=impersonate, allow_redirects=True)
        rec["latency_ms"] = int((time.perf_counter() - t0) * 1000)
        rec["status"] = r.status_code
        rec["bytes"] = len(r.content)
        rec["final_url"] = redact(str(r.url))
        h = {k.lower(): v for k, v in r.headers.items()}
        rec["content_type"] = h.get("content-type")
        # wire bytes (what the proxy bills) when the server declares them; body bytes are decoded size
        rec["content_length_header"] = int(h["content-length"]) if h.get("content-length", "").isdigit() else None
        rec["content_encoding"] = h.get("content-encoding")
        rec["cf_ray"] = h.get("cf-ray")
        rec["cf_mitigated"] = h.get("cf-mitigated")
        rec["server"] = h.get("server")
        try:
            raw_cookies = r.headers.get_list("set-cookie") if hasattr(r.headers, "get_list") else [h.get("set-cookie", "")]
        except Exception:
            raw_cookies = [h.get("set-cookie", "")]
        rec["set_cookie_names"] = sorted({c.split("=", 1)[0].strip() for c in raw_cookies if c})
        body = r.text if isinstance(r.text, str) else r.content.decode("utf-8", "replace")
        rec["markers"] = scan_markers(body)
        os.makedirs(BODIES, exist_ok=True)
        rec["body_file"] = os.path.relpath(body_path(board, label), HERE)
        with open(body_path(board, label), "w", encoding="utf-8") as fh:
            fh.write(body)
    except Exception as e:  # noqa: BLE001
        rec["latency_ms"] = int((time.perf_counter() - t0) * 1000)
        rec["error"] = redact(f"{type(e).__name__}: {e}")[:300]
    RECORDS.append(rec)
    _append_log(rec)
    m = ",".join(f"{k}={v}" for k, v in rec["markers"].items()) or "-"
    print(f"  {board:8s} {mode:8s} {'sticky' if sessid else 'fresh ':6s} {label:28s} "
          f"status={rec['status']} bytes={rec['bytes']} ms={rec['latency_ms']} "
          f"cf_ray={'y' if rec['cf_ray'] else 'n'} err={rec['error'] or '-'} markers={m}")
    return rec, body


def _append_log(rec):
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def pause(lo=1.5, hi=3.5, dry=False):
    if not dry:
        time.sleep(random.uniform(lo, hi))


# ───────────────────────────── Reed ──────────────────────────────────────────

def probe_reed(cfg, mx, dry, limit):
    print("\n== Reed ==")
    summary = {"search_fields": {}, "detail_fields": {}, "jsonld_keys": [], "expired": {}}
    search_url = "https://www.reed.co.uk/jobs/jobs-in-london"
    plan = []
    rec, body = fetch(cfg, "reed", "search_plain_requests", search_url, mode="requests",
                      max_per_board=mx, dry=dry)
    plan.append(rec)
    if limit and len(plan) >= limit:
        return summary
    pause(dry=dry)
    rec, body2 = fetch(cfg, "reed", "search_cffi_fresh", search_url, max_per_board=mx, dry=dry)
    plan.append(rec)
    pause(dry=dry)
    rec, body3 = fetch(cfg, "reed", "search_page2_cffi", search_url + "?pageno=2", max_per_board=mx, dry=dry)
    plan.append(rec)
    html = body2 or body or ""
    ids = []
    for m in re.finditer(r"/jobs/[a-z0-9-]+/(\d{6,9})", html):
        if m.group(1) not in ids:
            ids.append(m.group(1))
    summary["search_ids_found"] = len(ids)
    if html:
        summary["search_fields"] = {
            "job_card_attr": len(re.findall(r'data-qa="job-card"|class="job-card', html)),
            "salary_text": len(re.findall(r"£\s?\d", html)),
            "posted_text": len(re.findall(r"(?:\d+ (?:day|hour|week)s? ago|Yesterday|Today|Posted)", html)),
            "location_attr": len(re.findall(r'data-qa="job-card-location"|job-card-location|jobLocation', html)),
            "logo_img": len(re.findall(r'<img[^>]+(?:logo|companyLogo)', html, re.I)),
            "pagination": len(re.findall(r"pageno=\d+", html)),
            "embedded_json_script": len(re.findall(r"<script[^>]*>\s*window\.\w+\s*=\s*\{", html)),
        }
    if dry:
        ids = ["111111111", "222222222", "333333333"]
    for i, jid in enumerate(ids[:3]):
        pause(dry=dry)
        rec, dbody = fetch(cfg, "reed", f"detail_{i}", f"https://www.reed.co.uk/jobs/x/{jid}", max_per_board=mx, dry=dry)
        if dbody and not summary["jsonld_keys"]:
            for m in re.finditer(r'<script type="application/ld\+json">(.*?)</script>', dbody, re.S):
                try:
                    d = json.loads(m.group(1))
                    if isinstance(d, dict) and d.get("@type") == "JobPosting":
                        summary["jsonld_keys"] = sorted(d.keys())
                        summary["jsonld_sample_meta"] = {k: d.get(k) for k in
                                                         ("datePosted", "validThrough", "employmentType", "jobLocationType")}
                        bs = d.get("baseSalary")
                        summary["jsonld_salary_shape"] = bs if isinstance(bs, (dict, str)) else None
                        break
                except Exception:
                    continue
            summary["detail_fields"] = {
                "description_container": len(re.findall(r'description|job-description|itemprop="description"', dbody)),
                "salary": len(re.findall(r"£\s?\d", dbody)),
                "work_type_text": len(re.findall(r"Permanent|Contract|Temporary|Full-time|Part-time|full time|part time", dbody)),
                "posted_date": len(re.findall(r"datePosted|Posted|\d{1,2} \w+ \d{4}|ago", dbody)),
                "logo_img": len(re.findall(r'<img[^>]+logo', dbody, re.I)),
                "apply_count": len(re.findall(r"applications?", dbody, re.I)),
            }
    # expired / removed candidates: an old id and a far-off id
    old_ids = []
    if ids:
        try:
            old_ids.append(str(max(1_000_000, int(ids[0]) - 4_000_000)))
        except ValueError:
            pass
    old_ids.append("30000000")
    for i, jid in enumerate(old_ids[:2]):
        pause(dry=dry)
        rec, ebody = fetch(cfg, "reed", f"expired_candidate_{i}", f"https://www.reed.co.uk/jobs/x/{jid}", max_per_board=mx, dry=dry)
        summary["expired"][jid] = {"status": rec["status"], "final_url": rec["final_url"],
                                   "markers": rec["markers"], "bytes": rec["bytes"]}
    return summary


# ───────────────────────────── LinkedIn ──────────────────────────────────────

LI_SEARCH = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
LI_POSTING = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{}"


def li_summarise_search(html):
    return {
        "cards_li": len(re.findall(r"<li>", html)),
        "entity_urn": len(re.findall(r'data-entity-urn="urn:li:jobPosting:\d+"', html)),
        "title": len(re.findall(r"base-search-card__title", html)),
        "company": len(re.findall(r"base-search-card__subtitle", html)),
        "location": len(re.findall(r"job-search-card__location", html)),
        "time_datetime": len(re.findall(r'<time[^>]+datetime="', html)),
        "logo_delayed_url": len(re.findall(r"data-delayed-url=", html)),
        "salary_in_card": len(re.findall(r"job-search-card__salary-info", html)),
        "benefits_in_card": len(re.findall(r"job-search-card__benefits", html)),
        "easy_apply": len(re.findall(r"Easy Apply", html)),
    }


def li_summarise_posting(html):
    crit = re.findall(r'description__job-criteria-subheader">\s*([^<]+?)\s*<', html)
    return {
        "description_markup": len(re.findall(r"show-more-less-html__markup", html)),
        "criteria_headers": [c.strip() for c in crit],
        "salary": len(re.findall(r"compensation__salary", html)),
        "posted_time_ago": len(re.findall(r"posted-time-ago__text", html)),
        "num_applicants": len(re.findall(r"num-applicants__caption", html)),
        "closed_phrase": len(re.findall(r"no longer accepting applications", html, re.I)),
        "top_card_title": len(re.findall(r"top-card-layout__title", html)),
        "logo": len(re.findall(r"artdeco-entity-image", html)),
        "plain_text_chars_in_markup": len(re.sub(r"<[^>]+>", "", (re.search(
            r'show-more-less-html__markup[^>]*>(.*?)</div>', html, re.S) or re.search(r"(^)", "")).group(1))),
    }


def probe_linkedin(cfg, mx, dry, limit):
    print("\n== LinkedIn (guest API) ==")
    summary = {"search": {}, "posting_fresh": {}, "posting_sticky": {}, "closed": {}, "bogus": {}}
    ids = []
    n = 0
    for start in (0, 25, 50):
        url = LI_SEARCH + "?" + urlencode({"keywords": "", "location": "United Kingdom", "start": start})
        rec, body = fetch(cfg, "linkedin", f"guest_search_start{start}_fresh", url, max_per_board=mx, dry=dry)
        n += 1
        if body:
            summary["search"][f"start{start}"] = {"status": rec["status"], "bytes": rec["bytes"],
                                                  "ms": rec["latency_ms"], **li_summarise_search(body)}
            for m in re.finditer(r"urn:li:jobPosting:(\d+)", body):
                if m.group(1) not in ids:
                    ids.append(m.group(1))
        if limit and n >= limit:
            return summary
        pause(dry=dry)
    summary["distinct_ids_in_3_pages"] = len(ids)
    if dry:
        ids = ["4000000001", "4000000002", "4000000003"]
    sample = ids[:3]
    for i, jid in enumerate(sample):
        rec, body = fetch(cfg, "linkedin", f"posting_{i}_fresh", LI_POSTING.format(jid), max_per_board=mx, dry=dry)
        if body:
            summary["posting_fresh"][jid] = {"status": rec["status"], "bytes": rec["bytes"],
                                             "ms": rec["latency_ms"], **li_summarise_posting(body)}
        pause(dry=dry)
    sess = new_sessid()
    for i, jid in enumerate(sample):
        rec, body = fetch(cfg, "linkedin", f"posting_{i}_sticky", LI_POSTING.format(jid), sessid=sess, max_per_board=mx, dry=dry)
        if body:
            summary["posting_sticky"][jid] = {"status": rec["status"], "bytes": rec["bytes"],
                                              "ms": rec["latency_ms"], **li_summarise_posting(body)}
        pause(dry=dry)
    # one sticky search for comparison
    url = LI_SEARCH + "?" + urlencode({"keywords": "", "location": "United Kingdom", "start": 75})
    rec, body = fetch(cfg, "linkedin", "guest_search_start75_sticky", url, sessid=sess, max_per_board=mx, dry=dry)
    if body:
        summary["search"]["start75_sticky"] = {"status": rec["status"], "bytes": rec["bytes"],
                                               "ms": rec["latency_ms"], **li_summarise_search(body)}
    pause(dry=dry)
    # closed candidate: a real id from a Nov-2025 JobHunter log line, almost certainly closed now
    for label, jid in (("closed_candidate_4307090999", "4307090999"), ("bogus_id_1", "1")):
        rec, body = fetch(cfg, "linkedin", label, LI_POSTING.format(jid), max_per_board=mx, dry=dry)
        key = "closed" if "closed" in label else "bogus"
        summary[key] = {"status": rec["status"], "bytes": rec["bytes"], "final_url": rec["final_url"],
                        "markers": rec["markers"]}
        if body:
            summary[key].update(li_summarise_posting(body))
        pause(dry=dry)
    # the /jobs/view/ HTML page for the same closed id, to compare removal signals
    rec, body = fetch(cfg, "linkedin", "closed_candidate_jobs_view_html",
                      "https://www.linkedin.com/jobs/view/4307090999", max_per_board=mx, dry=dry)
    summary["closed_jobs_view_html"] = {"status": rec["status"], "bytes": rec["bytes"],
                                        "final_url": rec["final_url"], "markers": rec["markers"]}
    return summary


# ───────────────────────────── Indeed UK ─────────────────────────────────────

def indeed_mosaic_keys(html):
    """Return top-level keys of the first job card in mosaic-provider-jobcards, if parseable."""
    m = re.search(r'window\.mosaic\.providerData\["mosaic-provider-jobcards"\]\s*=\s*(\{.*?\});\s*\n', html, re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(1))
        results = d.get("metaData", {}).get("mosaicProviderJobCardsModel", {}).get("results", [])
        out = {"n_results": len(results)}
        if results:
            r0 = results[0]
            out["card_keys"] = sorted(r0.keys())
            for k in ("jobkey", "title", "company", "formattedLocation", "jobLocationCity",
                      "pubDate", "formattedRelativeTime", "jobTypes", "remoteLocation",
                      "companyBrandingAttributes", "salarySnippet", "extractedSalary", "expired"):
                if k in r0:
                    v = r0[k]
                    out[f"sample_{k}"] = v if not isinstance(v, (dict, list)) else (
                        sorted(v.keys()) if isinstance(v, dict) else f"list[{len(v)}]")
        return out
    except Exception as e:  # noqa: BLE001
        return {"parse_error": type(e).__name__}


def indeed_summary(rec, body):
    s = {"status": rec["status"], "bytes": rec["bytes"], "ms": rec["latency_ms"], "cf_ray": bool(rec["cf_ray"]),
         "cf_mitigated": rec["cf_mitigated"], "server": rec["server"], "markers": rec["markers"],
         "error": rec["error"]}
    if body:
        s["jks"] = len(set(re.findall(r'data-jk="([a-f0-9]{16})"', body)) | set(re.findall(r'"jobkey":"([a-f0-9]{16})"', body)))
        s["mosaic"] = indeed_mosaic_keys(body)
        s["title_chars"] = (re.search(r"<title>(.*?)</title>", body, re.S) or re.search(r"(^)", "")).group(1).strip()[:80]
    return s


def probe_indeed(cfg, mx, dry, limit):
    print("\n== Indeed UK ==")
    summary = {"plain": {}, "cffi_fresh": {}, "sticky": {}}
    q1 = "https://uk.indeed.com/jobs?" + urlencode({"q": "", "l": "United Kingdom"})
    q2 = "https://uk.indeed.com/jobs?" + urlencode({"q": "engineer", "l": "London"})
    n = 0
    # 1) plain python-requests, fresh IP
    for label, url in (("plain_search_uk", q1), ("plain_search_london", q2)):
        rec, body = fetch(cfg, "indeed", label, url, mode="requests", max_per_board=mx, dry=dry)
        summary["plain"][label] = indeed_summary(rec, body)
        n += 1
        if limit and n >= limit:
            return summary
        pause(dry=dry)
    # 2) curl_cffi impersonate chrome, fresh IP each request
    jk = None
    for label, url in (("cffi_fresh_search_uk", q1), ("cffi_fresh_search_london", q2),
                       ("cffi_fresh_search_london_start10", q2 + "&start=10")):
        rec, body = fetch(cfg, "indeed", label, url, max_per_board=mx, dry=dry)
        s = indeed_summary(rec, body)
        summary["cffi_fresh"][label] = s
        if body and not jk:
            jks = re.findall(r'data-jk="([a-f0-9]{16})"', body) or re.findall(r'"jobkey":"([a-f0-9]{16})"', body)
            jk = jks[0] if jks else None
        pause(dry=dry)
    if dry:
        jk = "0123456789abcdef"
    if jk:
        rec, body = fetch(cfg, "indeed", "cffi_fresh_viewjob", f"https://uk.indeed.com/viewjob?jk={jk}", max_per_board=mx, dry=dry)
        s = indeed_summary(rec, body)
        if body:
            s["jobDescriptionText_chars"] = len(re.sub(r"<[^>]+>", " ", (re.search(
                r'id="jobDescriptionText"[^>]*>(.*?)</div>\s*</div>', body, re.S) or re.search(r"(^)", "")).group(1)))
            s["initialData"] = bool(re.search(r"_initialData\s*=", body))
        summary["cffi_fresh"]["viewjob"] = s
        pause(dry=dry)
    # 3) sticky session: homepage first, then search, page 2, viewjob, same IP + cookie jar
    try:
        from curl_cffi import requests as cr
        sess_obj = None if dry else cr.Session(impersonate="chrome")
    except Exception:
        sess_obj = None
    sess = new_sessid()
    steps = [("sticky_homepage", "https://uk.indeed.com/"), ("sticky_search_london", q2),
             ("sticky_search_london_start10", q2 + "&start=10")]
    for label, url in steps:
        rec, body = fetch(cfg, "indeed", label, url, sessid=sess, session=sess_obj, max_per_board=mx, dry=dry)
        s = indeed_summary(rec, body)
        summary["sticky"][label] = s
        if body and not jk:
            jks = re.findall(r'data-jk="([a-f0-9]{16})"', body)
            jk = jks[0] if jks else None
        pause(2.5, 5.0, dry=dry)
    if jk:
        rec, body = fetch(cfg, "indeed", "sticky_viewjob", f"https://uk.indeed.com/viewjob?jk={jk}",
                          sessid=sess, session=sess_obj, max_per_board=mx, dry=dry)
        s = indeed_summary(rec, body)
        if body:
            s["initialData"] = bool(re.search(r"_initialData\s*=", body))
        summary["sticky"]["viewjob"] = s
        pause(dry=dry)
        # bogus jk → what does "not found" look like (removal evidence)?
        rec, body = fetch(cfg, "indeed", "sticky_viewjob_bogus", "https://uk.indeed.com/viewjob?jk=0000000000000000",
                          sessid=sess, session=sess_obj, max_per_board=mx, dry=dry)
        summary["sticky"]["viewjob_bogus"] = indeed_summary(rec, body)
    return summary


# ───────────────────────────── main ──────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--boards", default="reed,linkedin,indeed")
    ap.add_argument("--max-per-board", type=int, default=40)
    ap.add_argument("--limit", type=int, default=0, help="smoke test: stop each board after N requests")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if args.max_per_board > 40:
        sys.exit("refusing: --max-per-board above 40 exceeds the agreed budget")

    cfg = load_proxy()
    if cfg is None:
        sys.exit("No proxy configured. Export PROXY_URL, or PROXY_HOST/PROXY_PORT/PROXY_USERNAME/PROXY_PASSWORD, "
                 "then re-run. Nothing was requested.")
    print(f"proxy configured: host={cfg['host']} port={cfg['port']} (credentials loaded from env, not shown)")
    print(f"budget: {args.max_per_board} requests per board; log: {LOG}")
    if args.dry_run:
        print("DRY RUN: no network requests will be made\n")

    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    boards = [b.strip() for b in args.boards.split(",") if b.strip()]
    out = {"started_at": started, "summaries": {}}
    for b in boards:
        fn = {"reed": probe_reed, "linkedin": probe_linkedin, "indeed": probe_indeed}[b]
        try:
            out["summaries"][b] = fn(cfg, args.max_per_board, args.dry_run, args.limit)
        except Exception as e:  # noqa: BLE001
            out["summaries"][b] = {"fatal": redact(f"{type(e).__name__}: {e}")}
            print(f"  !! {b} probe aborted: {redact(str(e))[:200]}")
    out["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")

    # per-board roll-up from this run's records
    roll = {}
    for r in RECORDS:
        if r["status"] == "DRY":
            continue
        b = roll.setdefault(r["board"], {"requests": 0, "ok_200": 0, "blocked_or_error": 0, "bytes_total": 0,
                                         "statuses": {}, "latency_ms": []})
        b["requests"] += 1
        b["bytes_total"] += r["bytes"] or 0
        key = str(r["status"] if r["status"] is not None else (r["error"] or "error").split(":")[0])
        b["statuses"][key] = b["statuses"].get(key, 0) + 1
        if r["latency_ms"] is not None:
            b["latency_ms"].append(r["latency_ms"])
        soft_block = any(k in r["markers"] for k in ("cf_just_a_moment", "cf_challenge", "captcha",
                                                      "access_denied", "indeed_verification", "li_authwall"))
        if r["status"] == 200 and not soft_block:
            b["ok_200"] += 1
        else:
            b["blocked_or_error"] += 1
    for b in roll.values():
        lat = b.pop("latency_ms")
        b["latency_ms_median"] = sorted(lat)[len(lat) // 2] if lat else None
        b["success_rate"] = round(b["ok_200"] / b["requests"], 2) if b["requests"] else None
    out["rollup"] = roll
    out["request_counts"] = dict(COUNTS)
    if not args.dry_run:
        with open(SUMMARY, "w", encoding="utf-8") as fh:
            json.dump(out, fh, indent=2, ensure_ascii=False, default=str)
        print(f"\nsummary written: {SUMMARY}")
        print(json.dumps(roll, indent=2))
    print(f"requests made per board: {COUNTS}")


if __name__ == "__main__":
    main()
