from datetime import UTC, datetime, timedelta
from decimal import Decimal

from crawler.parse.common import (
    html_to_text,
    is_uk_workplace,
    normalise_work_type,
    parse_posted_at,
    parse_salary,
)

NOW = datetime(2026, 10, 3, 12, 0, tzinfo=UTC)


def test_salary_range_per_annum():
    assert parse_salary("£60,000 - £70,000 per annum") == (Decimal("60000"), Decimal("70000"), "year")


def test_salary_k_shorthand_and_hourly():
    assert parse_salary("£40k - £45k") == (Decimal("40000"), Decimal("45000"), "year")
    assert parse_salary("£12.50 per hour") == (Decimal("12.50"), Decimal("12.50"), "hour")
    assert parse_salary("£450 - £500 per day") == (Decimal("450"), Decimal("500"), "day")


def test_salary_range_without_second_pound_sign():
    assert parse_salary("£13.50 – 18.50 per hour OTE") == (Decimal("13.50"), Decimal("18.50"), "hour")
    assert parse_salary("£16.00–£18.00 per hour") == (Decimal("16.00"), Decimal("18.00"), "hour")


def test_salary_slash_units():
    assert parse_salary("£9.00/hr - £13.89/hr") == (Decimal("9.00"), Decimal("13.89"), "hour")
    assert parse_salary("£60,000.00/yr - £70,000.00/yr") == (Decimal("60000.00"), Decimal("70000.00"), "year")


def test_posted_day_month_without_year():
    assert parse_posted_at("3 September by Orona Limited", NOW) == datetime(2026, 9, 3, tzinfo=UTC)
    assert parse_posted_at("28 December", NOW) == datetime(2025, 12, 28, tzinfo=UTC)
    assert parse_posted_at("1 hr ago by Appcast", NOW) == NOW - timedelta(hours=1)


def test_salary_up_to_and_from():
    assert parse_salary("Up to £35,000 a year") == (None, Decimal("35000"), "year")
    assert parse_salary("From £28,000 per annum") == (Decimal("28000"), None, "year")


def test_salary_absent_or_non_gbp_period():
    assert parse_salary("Competitive") == (None, None, None)
    assert parse_salary(None) == (None, None, None)
    lo, hi, per = parse_salary("£2,000 per month")
    assert (lo, hi, per) == (Decimal("2000"), Decimal("2000"), None)


def test_posted_relative_forms():
    assert parse_posted_at("3d ago", NOW) == NOW - timedelta(days=3)
    assert parse_posted_at("Posted 2 weeks ago", NOW) == NOW - timedelta(weeks=2)
    assert parse_posted_at("30+ days ago", NOW) == NOW - timedelta(days=30)
    assert parse_posted_at("Yesterday", NOW) == NOW - timedelta(days=1)
    assert parse_posted_at("Just posted", NOW) == NOW
    assert parse_posted_at("5 hours ago", NOW) == NOW - timedelta(hours=5)


def test_posted_absolute_forms():
    assert parse_posted_at("2026-10-01", NOW) == datetime(2026, 10, 1, tzinfo=UTC)
    assert parse_posted_at("1 October 2026", NOW) == datetime(2026, 10, 1, tzinfo=UTC)
    assert parse_posted_at("2026-10-01T09:30:00Z", NOW) == datetime(2026, 10, 1, 9, 30, tzinfo=UTC)
    assert parse_posted_at("New", NOW) is None  # no substring guessing


def test_work_type():
    assert normalise_work_type("Permanent, full-time") == "full time"
    assert normalise_work_type("Contract, full-time") == "contract"
    assert normalise_work_type("Part-time") == "part time"
    assert normalise_work_type("Temporary") == "temporary"
    assert normalise_work_type("FULL_TIME") == "full time"
    assert normalise_work_type("Permanent") is None
    assert normalise_work_type(None) is None


def test_uk_validity():
    assert is_uk_workplace("Manchester, England, United Kingdom")
    assert is_uk_workplace("Leeds LS9")
    assert is_uk_workplace("Remote, United Kingdom")
    assert is_uk_workplace("Remote", "You must be UK-based with the right to work in the UK.")
    assert not is_uk_workplace("Remote", "Work from anywhere in the world.")
    assert not is_uk_workplace("Dublin, Ireland")
    assert not is_uk_workplace("Remote")


def test_uk_metro_areas_and_foreign_namesakes():
    for loc in ("Greater Burnley Area", "Worcester and Kidderminster Area", "Sunderland, Tyne & Wear",
                "Dalkeith, Midlothian", "Virginia Water, Surrey", "Belfast, Northern Ireland, United Kingdom"):
        assert is_uk_workplace(loc), loc
    for loc in ("Norfolk, Virginia", "Durham, NC", "New City, New York", "Somerset, Kentucky",
                "Dublin, County Dublin", "Halifax, Nova Scotia, Canada"):
        assert not is_uk_workplace(loc), loc


def test_html_to_text_strips_markup_and_nav():
    html = """<div><nav>Home | Jobs</nav><h2>About</h2><p>Line one.</p><ul><li>Python</li><li>SQL</li></ul>
    <script>var x=1</script><button>Apply</button><p>Bye&nbsp;now.</p></div>"""
    txt = html_to_text(html)
    assert "Home" not in txt and "Apply" not in txt and "var x" not in txt
    assert "About\n" in txt and "- Python\n- SQL" in txt and txt.endswith("Bye now.")


def test_proxy_url_carries_session_and_lifetime(monkeypatch):
    from crawler.config import Proxy
    p = Proxy("http", "proxy.example", 7777, "user-cc-GB", "p@ss")
    monkeypatch.delenv("PROXY_SESSION_MINUTES", raising=False)
    assert p.url() == "http://user-cc-GB:p%40ss@proxy.example:7777"
    assert "-sessid-abc" in p.url("abc") and "sesstime" not in p.url("abc")
    monkeypatch.setenv("PROXY_SESSION_MINUTES", "30")
    assert "user-cc-GB-sessid-abc-sesstime-30" in p.url("abc")
    assert p.redact("user-cc-GB:p@ss failed") == "***:*** failed"


def test_block_classifier_ignores_marker_words_inside_job_text():
    from crawler.http import Fetcher
    advert = ("<html><head><title>Team Leader - Southfields Care Home</title></head><body>"
              + "<p>Refer a friend. This form is protected by Google reCAPTCHA. Please verify you are human.</p>" * 50
              + "<p>Just a moment of your time.</p>" + "x" * 40_000 + "</body></html>")
    assert Fetcher.classify(200, advert, {}, None) == ("ok", None)
    challenge = "<html><head><title>Just a moment...</title></head><body><div id='cf-chl-widget'></div></body></html>" + "y" * 300
    assert Fetcher.classify(200, challenge, {}, None) == ("blocked", "cf_challenge")
    widget = "<html><head><title>Verify</title></head><body><div class=\"g-recaptcha\" data-sitekey=\"k\"></div></body></html>" + "z" * 300
    assert Fetcher.classify(200, widget, {}, None) == ("blocked", "captcha")
    assert Fetcher.classify(200, widget + "z" * 70_000, {}, None) == ("ok", None)
    assert Fetcher.classify(403, challenge, {}, None) == ("blocked", "http_403_cf_challenge")
    assert Fetcher.classify(403, "nope" * 100, {"cf-mitigated": "challenge"}, None) == ("blocked", "http_403_cf_challenge")
    signin = "<html><head><title>Sign In | Indeed Accounts</title></head><body>" + "a" * 300 + "</body></html>"
    assert Fetcher.classify(200, signin, {}, None) == ("blocked", "login_wall")
    assert Fetcher.classify(200, "<title>Sign Language Interpreter jobs</title>" + "b" * 300, {}, None) == ("ok", None)


def test_proxy_host_may_carry_scheme_and_port(monkeypatch):
    from crawler.config import load_proxy
    monkeypatch.delenv("PROXY_URL", raising=False)
    monkeypatch.setenv("PROXY_USERNAME", "u")
    monkeypatch.setenv("PROXY_PASSWORD", "p")
    for host, port_env, want in (("pr.example.io", None, ("pr.example.io", 7777)),
                                 ("pr.example.io", "8000", ("pr.example.io", 8000)),
                                 ("pr.example.io:9000", None, ("pr.example.io", 9000)),
                                 ("http://pr.example.io:9001", "1", ("pr.example.io", 9001))):
        monkeypatch.setenv("PROXY_HOST", host)
        if port_env:
            monkeypatch.setenv("PROXY_PORT", port_env)
        else:
            monkeypatch.delenv("PROXY_PORT", raising=False)
        p = load_proxy()
        assert (p.host, p.port) == want
        assert p.url("s").endswith(f"@{want[0]}:{want[1]}")


def test_double_escaped_markup_in_source_text_becomes_plain_text():
    from crawler.parse.common import html_to_text
    src = ("<div><p>The ideal candidate:</p>&lt;ul data-editing-info=\"{&quot;a&quot;:true}\"&gt;<p>Life actuary</p>"
           "<p>the Service Standard&amp;#39;s rules, salary &lt; £40k, 3 &lt;5 years</p></div>")
    out = html_to_text(src)
    assert "<ul" not in out and "&#39;" not in out and "Standard's" in out
    assert "salary < £40k" in out and "3 <5 years" in out
