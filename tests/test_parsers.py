"""Parser tests on synthetic markup shaped like each board's real pages. Saved probe bodies
(probe/bodies/*.html) are used in addition when present."""
import json
from datetime import UTC, datetime
from decimal import Decimal

from crawler.parse import indeed, linkedin, reed

NOW = datetime(2026, 10, 3, 12, 0, tzinfo=UTC)

LI_SEARCH = """
<li><div class="base-card relative w-full hover:no-underline focus:no-underline base-card--link base-search-card base-search-card--link job-search-card"
 data-entity-urn="urn:li:jobPosting:4400000001" data-tracking-id="x">
 <a class="base-card__full-link" href="https://uk.linkedin.com/jobs/view/senior-python-developer-at-acme-4400000001?refId=abc&trackingId=def">
 <span class="sr-only">Senior Python Developer</span></a>
 <div class="search-entity-media"><img class="artdeco-entity-image" data-delayed-url="https://media.licdn.com/dms/image/acme.png" alt=""/></div>
 <div class="base-search-card__info"><h3 class="base-search-card__title">Senior Python Developer</h3>
 <h4 class="base-search-card__subtitle"><a class="hidden-nested-link" href="#">Acme Analytics</a></h4>
 <div class="base-search-card__metadata"><span class="job-search-card__location">Manchester, England, United Kingdom</span>
 <time class="job-search-card__listdate" datetime="2026-10-01">2 days ago</time></div></div></div></li>
"""

LI_POSTING = """
<section class="top-card-layout"><h2 class="top-card-layout__title">Senior Python Developer</h2>
<h4 class="top-card-layout__second-subline"><span class="topcard__flavor"><a class="topcard__org-name-link" href="#">Acme Analytics</a></span>
<span class="topcard__flavor topcard__flavor--bullet">Manchester, England, United Kingdom</span>
<span class="posted-time-ago__text topcard__flavor--metadata">3 days ago</span></h4>
<div class="salary compensation__salary">£60,000.00/yr - £70,000.00/yr</div></section>
<section class="description"><div class="show-more-less-html__markup"><p>We are hiring.</p><ul><li>Python</li><li>SQL</li></ul>
<p>Apply now.</p></div><button class="show-more-less-html__button">Show more</button></section>
<ul class="description__job-criteria-list"><li class="description__job-criteria-item">
<h3 class="description__job-criteria-subheader">Seniority level</h3><span class="description__job-criteria-text">Mid-Senior level</span></li>
<li class="description__job-criteria-item"><h3 class="description__job-criteria-subheader">Employment type</h3>
<span class="description__job-criteria-text">Full-time</span></li></ul>
"""

INDEED_SEARCH = """<html><script>window.mosaic = window.mosaic || {};window.mosaic.providerData = window.mosaic.providerData || {};
window.mosaic.providerData["mosaic-provider-jobcards"]={"metaData":{"mosaicProviderJobCardsModel":{"results":[
{"jobkey":"a1b2c3d4e5f60718","title":"Warehouse Operative","company":"Northern Logistics","formattedLocation":"Leeds LS9",
 "pubDate":1790726400000,"formattedRelativeTime":"2 days ago","jobTypes":["Temporary","Full-time"],
 "extractedSalary":{"min":12.5,"max":12.5,"type":"hourly"},"salarySnippet":{"text":"£12.50 an hour"},
 "companyBrandingAttributes":{"logoUrl":"https://d2q79iu7y748jz.cloudfront.net/s/_logo/x.png"},"remoteLocation":false}
]}}};
window.mosaic.providerData["mosaic-provider-other"]={};</script></html>"""


REED_DETAIL = """<html><head><script type="application/ld+json">%s</script></head><body>
<div data-qa="job-details-header"><h1 data-qa="job-title">Senior Python Developer</h1>
<div data-qa="job-posted-by">29 September by Acme Analytics Ltd</div>
<ul data-qa="job-metadata"><li data-qa="job-metadata-salary">£60,000 - £70,000 per annum</li>
<li data-qa="job-metadata-location">Manchester, Lancashire</li><li>Permanent, full-time</li><li>Hybrid</li></ul></div>
<div data-qa="similar-jobs-container"><ul data-qa="job-metadata"><li data-qa="job-metadata-salary">£11 - £14 per hour</li>
<li data-qa="job-metadata-location">Leeds</li><li>Temporary, part-time</li></ul></div>
<a href="/jobs/senior-python-developer/101">Senior Python Developer</a></body></html>""".replace("%s", json.dumps({
    "@context": "http://schema.org", "@type": "JobPosting", "title": "Senior Python Developer",
    "description": "<p>We are hiring.</p><ul><li>Python</li></ul>", "datePosted": "2026-09-29T00:00:00Z",
    "validThrough": "2026-11-10T00:00:00Z", "employmentType": ["FULL_TIME", "PERMANENT"],
    "hiringOrganization": {"@type": "Organization", "name": "Acme Analytics Ltd", "logo": "https://resources.reed.co.uk/logo.png"},
    "jobLocation": {"@type": "Place", "address": {"addressLocality": "Manchester", "addressRegion": "Lancashire", "addressCountry": "GB"}},
    "identifier": {"@type": "PropertyValue", "name": "Reed", "value": "101"}}))


def test_linkedin_search_cards():
    cards = linkedin.parse_search(LI_SEARCH)
    assert len(cards) == 1
    c = cards[0]
    assert c["source_job_id"] == "4400000001"
    assert c["url"] == "https://www.linkedin.com/jobs/view/4400000001/"
    assert c["title"] == "Senior Python Developer" and c["company"] == "Acme Analytics"
    assert c["location"] == "Manchester, England, United Kingdom"
    assert c["company_logo_url"].endswith("acme.png") and c["_posted_text"] == "2026-10-01"
    assert c["posted_at"] == datetime(2026, 10, 1, tzinfo=UTC) and c["_posted_exact"]


def test_linkedin_posting():
    r = linkedin.parse_posting(LI_POSTING, "4400000001", NOW)
    assert r["status"] == "ok"
    j = r["job"]
    assert j["title"] == "Senior Python Developer" and j["company"] == "Acme Analytics"
    assert j["work_type"] == "full time"
    assert j["description"] == "We are hiring.\n- Python\n- SQL\n\nApply now."
    assert (j["salary_min"], j["salary_max"], j["salary_period"]) == (Decimal("60000.00"), Decimal("70000.00"), "year")
    assert j["posted_at"].date().isoformat() == "2026-09-30"


def test_linkedin_closed():
    html = '<div><figure class="closed-job"></figure><p>No longer accepting applications</p></div>'
    assert linkedin.parse_posting(html, "1", NOW)["status"] == "removed"


def test_indeed_search_mosaic():
    cards = indeed.parse_search(INDEED_SEARCH, NOW)
    assert len(cards) == 1
    c = cards[0]
    assert c["source_job_id"] == "a1b2c3d4e5f60718" and c["url"].endswith("jk=a1b2c3d4e5f60718")
    assert c["work_type"] == "temporary"
    assert (c["salary_min"], c["salary_max"], c["salary_period"]) == (Decimal("12.5"), Decimal("12.5"), "hour")
    assert c["posted_at"] == datetime(2026, 9, 30, 0, 0, tzinfo=UTC)
    assert c["company_logo_url"].endswith("x.png")


def test_indeed_salary_sentinels_and_footer():
    assert indeed._salary_from_extracted({"min": 35000, "max": -1, "type": "YEARLY"}) == (Decimal("35000"), None, "year")
    assert indeed._salary_from_extracted({"min": 0, "max": 14.36, "type": "HOURLY"}) == (None, Decimal("14.36"), "hour")
    assert indeed._salary_from_extracted({"min": 0, "max": 0, "type": "HOURLY"}) == (None, None, None)
    f = indeed.footer_fields("Great role.\n\nJob Types: Part-time, Permanent\n\nPay: £12.88 per hour\n\nWork Location: In person")
    assert f == {"work_type": "part time", "salary_min": Decimal("12.88"), "salary_max": Decimal("12.88"), "salary_period": "hour"}
    assert indeed.footer_fields("Job Type: Permanent\n\nPay: Up to £30,000.00 per year") == {
        "work_type": None, "salary_min": None, "salary_max": Decimal("30000.00"), "salary_period": "year"}
    assert indeed.footer_fields("no footer here") == {}


def test_reed_detail_jsonld():
    r = reed.parse_detail(REED_DETAIL, "https://www.reed.co.uk/jobs/senior-python-developer/101", NOW)
    assert r["status"] == "ok"
    j = r["job"]
    assert j["source_job_id"] == "101" and j["company"] == "Acme Analytics Ltd"
    assert j["location"] == "Manchester, Lancashire" and j["work_type"] == "full time"
    assert (j["salary_min"], j["salary_max"], j["salary_period"]) == (Decimal("60000"), Decimal("70000"), "year")
    assert j["description"] == "We are hiring.\n- Python"
    assert j["posted_at"] == datetime(2026, 9, 29, tzinfo=UTC)
    assert j["company_logo_url"].endswith("logo.png")
    assert j["_remote"] is False


def test_reed_detail_from_page_data():
    jd = {"id": 57341124, "title": "Goods In Operator - Days", "isLive": True, "isSuspended": False,
          "description": "<p><strong>Contract Type:</strong> Permanent</p><ul><li>Shift work</li></ul>",
          "displayDate": "2026-09-14T09:34:48.217", "createdDate": "2026-09-14T09:34:48.247",
          "jobSalary": {"displaySalary": "£ 13.63 per hour", "from": 13.63, "to": 13.63, "type": {"id": 1, "name": "per hour"}},
          "jobLocation": {"locationName": "East London", "isRemoteJob": False, "countryCode": "GB"},
          "jobContractType": {"id": 1, "name": "Permanent"}, "jobEmploymentHours": {"isFullTime": True, "isPartTime": False},
          "jobOwner": {"profileName": "Greencore"}}
    nd = {"props": {"pageProps": {"consolidatedJobDetails": {"jobDetails": jd}}}}
    html = (f'<html><body><div data-qa="job-posted-by">14 September by Greencore</div>'
            f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(nd)}</script></body></html>')
    r = reed.parse_detail(html, "https://www.reed.co.uk/jobs/goods-in-operator-days/57341124", NOW)
    assert r["status"] == "ok"
    j = r["job"]
    assert j["source_job_id"] == "57341124" and j["company"] == "Greencore" and j["location"] == "East London"
    assert (j["salary_min"], j["salary_max"], j["salary_period"]) == (Decimal("13.63"), Decimal("13.63"), "hour")
    assert j["work_type"] == "full time" and j["_country"] == "GB"
    assert j["posted_at"] == datetime(2026, 9, 14, 9, 34, 48, 217000, tzinfo=UTC)
    assert j["description"] == "Contract Type: Permanent\n- Shift work"
    jd["jobSalary"] = {"displaySalary": "Salary negotiable", "from": 45000, "to": 60000, "type": {"name": "per annum"}}
    jd["jobContractType"] = {"name": "Contract"}
    r = reed.parse_detail(html.replace(json.dumps(nd), json.dumps(nd)), "https://www.reed.co.uk/jobs/x/57341124", NOW)
    j = reed.parse_detail(f'<html><body><script id="__NEXT_DATA__" type="application/json">{json.dumps(nd)}</script></body></html>',
                          "https://www.reed.co.uk/jobs/x/57341124", NOW)["job"]
    assert (j["salary_min"], j["salary_max"], j["salary_period"]) == (None, None, None) and j["work_type"] == "contract"
    jd["isLive"] = False
    assert reed.parse_detail(f'<html><body><script id="__NEXT_DATA__" type="application/json">{json.dumps(nd)}</script></body></html>',
                             "https://www.reed.co.uk/jobs/x/57341124", NOW)["status"] == "removed"


def test_reed_sitemap_search_urls():
    from crawler.sources.reed import page_url, sitemap_search_urls
    xml = """<urlset><url><loc>https://www.reed.co.uk/jobs/1st-line-support-jobs?keywords=1st%20line%20support</loc></url>
    <url><loc>https://www.reed.co.uk/jobs/1st-line-support-jobs-in-leeds?locationid=1&amp;keywords=1st%20line%20support</loc></url>
    <url><loc>https://www.reed.co.uk/jobs/1st-line-support-jobs-in-leeds?locationid=1&amp;keywords=1st%20line%20support</loc></url>
    <url><loc>https://www.reed.co.uk/location/east-anglia</loc></url></urlset>"""
    urls = sitemap_search_urls(xml)
    assert urls == ["https://www.reed.co.uk/jobs/1st-line-support-jobs?keywords=1st%20line%20support",
                    "https://www.reed.co.uk/jobs/1st-line-support-jobs-in-leeds?locationid=1&keywords=1st%20line%20support"]
    assert page_url(urls[1], 2).endswith("&sortby=DisplayDate&take=500&pageno=3")
    assert page_url("https://www.reed.co.uk/jobs/jobs-in-leeds", 0) == "https://www.reed.co.uk/jobs/jobs-in-leeds?sortby=DisplayDate&take=500"


def test_reed_list_links_fallback():
    cards = reed.parse_list(REED_DETAIL)
    assert cards and cards[0]["source_job_id"] == "101" and cards[0]["title"] == "Senior Python Developer"


def test_reed_list_next_data():
    nd = {"props": {"pageProps": {"searchResults": {"count": 22207, "jobs": [
        {"url": "/jobs/zoom-acton-cycle-delivery/57344012", "logoImage": "/logos/x.png",
         "jobDetail": {"jobId": 57344012, "jobTitle": "Cycle Delivery Team Member", "displayLocationName": "London",
                       "dateCreated": "2026-09-14T17:16:03", "expiryDate": "2026-11-14T23:55:00", "isFullTime": True,
                       "isPartTime": False, "workingOption": "onSite", "eligibleUkOnly": True}}]}}}}
    html = f'<html><body><script id="__NEXT_DATA__" type="application/json">{json.dumps(nd)}</script></body></html>'
    r = reed.search_results(html)
    assert r["count"] == 22207 and len(r["cards"]) == 1
    c = r["cards"][0]
    assert c["source_job_id"] == "57344012" and c["url"] == "https://www.reed.co.uk/jobs/zoom-acton-cycle-delivery/57344012"
    assert c["title"] == "Cycle Delivery Team Member" and c["location"] == "London"
    assert c["_logo"] == "https://www.reed.co.uk/logos/x.png"


REED_API = {"result": {"jobDetails": {
    "id": 57350668, "title": "Male Support Worker", "description": "<p>Support adults in <b>Leeds</b>.</p><ul><li>Days</li></ul>",
    "isLive": True, "isSuspended": False, "displayDate": "2026-10-01T09:00:00",
    "jobLocation": {"locationName": "Queensbury", "countyName": "West Yorkshire", "countryCode": "GB"},
    "jobOwner": {"profileName": None, "ouName": "Turning Point", "profileLogoImage": "Banner_1.png", "ouLogoImage": "Logo_1.png"},
    "jobSalary": {"displaySalary": "£ 28,000 - £ 33,000 per annum", "type": {"name": "per annum"}},
    "jobContractType": {"name": "Permanent"}, "jobEmploymentHours": {"isFullTime": True, "isPartTime": False}}}}


def test_reed_api_detail():
    import json as _json
    url = "https://www.reed.co.uk/jobs/male-support-worker/57350668"
    r = reed.parse_api(_json.dumps(REED_API), url, NOW)
    j = r["job"]
    assert r["status"] == "ok" and j["title"] == "Male Support Worker" and j["company"] == "Turning Point"
    assert j["location"] == "Queensbury, West Yorkshire" and j["work_type"] == "full time"
    assert j["company_logo_url"] == "https://resources.reed.co.uk/profileimages/logos/thumbs/Logo_1.png?w=384&q=75"
    assert (j["salary_min"], j["salary_max"], j["salary_period"]) == (Decimal("28000"), Decimal("33000"), "year")
    assert j["description"].startswith("Support adults in Leeds.") and "- Days" in j["description"]
    gone = _json.loads(_json.dumps(REED_API))
    gone["result"]["jobDetails"]["isLive"] = False
    assert reed.parse_api(_json.dumps(gone), url, NOW)["status"] == "removed"
    assert reed.parse_api('{"message":"no Route matched"}', url, NOW)["status"] == "unknown"
    assert reed.parse_api("<html>", url, NOW)["status"] == "unknown"


def test_reed_shown_location():
    assert reed._shown_location({"locationName": "Brighton", "countyName": "East Sussex"}) == "Brighton, East Sussex"
    assert reed._shown_location({"locationName": "West London", "countyName": "London"}) == "West London, London"
    assert reed._shown_location({"locationName": "City of London", "countyName": "London"}) == "City of London, London"
    assert reed._shown_location({"locationName": "Bedfordshire", "countyName": "Bedfordshire"}) == "Bedfordshire"
    assert reed._shown_location({"locationName": None, "countyName": "Essex"}) == "Essex"
    assert reed._shown_location({}) is None


def test_search_variants():
    from crawler.sources import indeed as I
    from crawler.sources import linkedin as L
    lq = L.queries()
    assert "United Kingdom|nurse" in lq and f"United Kingdom|nurse|{L.WIDE_TPR}" in lq
    assert lq.index(f"United Kingdom|nurse|{L.WIDE_TPR}") < lq.index("United Kingdom|nurse")
    assert "f_TPR=r2592000" in L.search_url("Leeds, United Kingdom", "nurse", 2, "r2592000") and "start=20" in L.search_url("Leeds", "", 2)
    iq = I.queries()
    town = I.UK_TOWNS[0]
    assert iq.index(f"{town}|") < iq.index(f"{town}||relevance")
    assert iq.index(f"{town}||relevance") < iq.index(next(q for q in iq if q.count("|") == 1 and q.split("|")[0] not in I.CITIES[:40] and q.split("|")[1]))
    assert "sort=date" in I.search_url("Leeds", "nurse") and "sort=" not in I.search_url("Leeds", "nurse", relevance=True)
    assert "fromage=14" in I.search_url("Leeds", "nurse", relevance=True)
