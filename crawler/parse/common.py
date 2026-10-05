"""Field normalisers shared by the board parsers. Pure functions; None when the source gives nothing usable."""
from __future__ import annotations

import html as _html
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation

from bs4 import BeautifulSoup, NavigableString

_BLOCK = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "table",
          "section", "article", "header", "footer", "blockquote", "pre", "dd", "dt", "dl"}
_DROP = {"script", "style", "noscript", "svg", "button", "form", "input", "nav", "iframe", "template"}


_LEFTOVER_TAG = re.compile(r"</?(?:ul|ol|li|p|div|span|br|strong|b|i|em|u|a|font|h[1-6]|table|tr|td|th|tbody|thead)\b"
                           r"[^<>]{0,400}>", re.I)


def html_to_text(html: str | None, root_selector: str | None = None) -> str | None:
    if not html:
        return None
    soup = BeautifulSoup(html, "lxml")
    node = soup.select_one(root_selector) if root_selector else soup
    if node is None:
        return None
    for t in node.find_all(list(_DROP)):
        t.decompose()
    parts: list[str] = []

    def walk(el):
        for child in el.children:
            if isinstance(child, NavigableString):
                parts.append(str(child))
            elif child.name == "br":
                parts.append("\n")
            elif child.name == "li":
                parts.append("\n- ")
                walk(child)
            elif child.name in _BLOCK:
                parts.append("\n")
                walk(child)
                parts.append("\n")
            else:
                walk(child)

    walk(node)
    text = _LEFTOVER_TAG.sub("", _html.unescape("".join(parts)))
    text = text.replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"\n\n(- )", r"\n\1", text).strip()
    return text or None


_NUM = r"£\s?(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*(k)?"
_NUM2 = r"(?:£\s?)?(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*(k)?"
_RANGE = re.compile(_NUM + r"(?:\s*/\s*[a-z]+)?\s*(?:-|–|—|to)\s*" + _NUM2, re.I)
_SINGLE = re.compile(_NUM, re.I)
_PERIOD = re.compile(
    r"(per\s+annum|p\.?a\.?\b|per\s+year|a\s+year|/\s*(?:year|yr)\b|annual(?:ly)?|yearly|"
    r"per\s+day|a\s+day|/\s*day\b|daily|day\s*rate|"
    r"per\s+hour|an\s+hour|/\s*(?:hour|hr)\b|hourly|p/h|ph\b|"
    r"per\s+week|a\s+week|/\s*(?:week|wk)\b|weekly|"
    r"per\s+month|a\s+month|/\s*(?:month|mo)\b|monthly)", re.I)


def _to_decimal(num: str, k: str | None) -> Decimal | None:
    try:
        d = Decimal(num.replace(",", ""))
    except InvalidOperation:
        return None
    if k:
        d *= 1000
    return d


def _period(text: str) -> str | None:
    m = _PERIOD.search(text)
    if not m:
        return None
    p = m.group(1).lower()
    if any(w in p for w in ("annum", "year", "yr", "annual", "p.a", "pa")):
        return "year"
    if "day" in p or "daily" in p:
        return "day"
    if "hour" in p or "hr" in p or "p/h" in p or p == "ph":
        return "hour"
    if "week" in p or "wk" in p:
        return "week"
    if "month" in p or "mo" in p:
        return "month"
    return None


def parse_salary(text: str | None) -> tuple[Decimal | None, Decimal | None, str | None]:
    """GBP text -> (min, max, period) with period year|day|hour|None. Weekly/monthly keep amounts, period None."""
    if not text:
        return None, None, None
    t = text.replace("\xa0", " ")
    period = _period(t)
    m = _RANGE.search(t)
    if m:
        lo = _to_decimal(m.group(1), m.group(2) or m.group(4))
        hi = _to_decimal(m.group(3), m.group(4))
        if lo is not None and hi is not None and lo > hi:
            lo, hi = hi, lo
    else:
        m = _SINGLE.search(t)
        if not m:
            return None, None, None
        v = _to_decimal(m.group(1), m.group(2))
        low = t.lower()
        if "up to" in low or "maximum" in low or "max " in low:
            lo, hi = None, v
        elif "from" in low or "minimum" in low or "starting" in low:
            lo, hi = v, None
        else:
            lo, hi = v, v
    if period is None:
        ref = hi if hi is not None else lo
        if ref is not None and ref >= 10000:
            period = "year"
    if period in ("week", "month"):
        period = None
    return lo, hi, period


_REL = re.compile(r"(\d+)\s*\+?\s*(minute|min|hour|hr|h|day|d|week|wk|w|month|mo|year|yr|y)s?\b", re.I)
_UNIT = {"minute": "minutes", "min": "minutes", "hour": "hours", "hr": "hours", "h": "hours",
         "day": "days", "d": "days", "week": "weeks", "wk": "weeks", "w": "weeks",
         "month": "months", "mo": "months", "year": "years", "yr": "years", "y": "years"}
_ABS_FORMATS = ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%SZ",
                "%d %B %Y", "%d %b %Y", "%B %d, %Y", "%b %d, %Y", "%d/%m/%Y")


def parse_posted_at(text: str | None, now: datetime) -> datetime | None:
    """Relative ('3d ago', 'Yesterday', '30+ days ago') or absolute dates -> aware UTC datetime, else None."""
    if not text:
        return None
    t = str(text).strip()
    if not t:
        return None
    for fmt in _ABS_FORMATS:
        try:
            dt = datetime.strptime(t.replace("Z", "+0000") if fmt.endswith("Z") else t, fmt)
            return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(t.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        pass
    low = t.lower()
    m = re.search(r"\b(\d{1,2})\s+(january|february|march|april|may|june|july|august|september|october|november|"
                  r"december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\b(?!\s+\d{4})", low)
    if m:
        for fmt in ("%d %B %Y", "%d %b %Y"):
            month = m.group(2)[:3] if fmt == "%d %b %Y" else m.group(2)
            try:
                dt = datetime.strptime(f"{m.group(1)} {month} {now.year}", fmt).replace(tzinfo=UTC)
                return dt.replace(year=now.year - 1) if dt > now + timedelta(days=1) else dt
            except ValueError:
                continue
    if re.search(r"\b(just posted|just now|today|moments ago|posted today)\b", low):
        return now
    if re.search(r"\byesterday\b", low):
        return now - timedelta(days=1)
    m = _REL.search(low)
    if m:
        n = int(m.group(1))
        unit = _UNIT[m.group(2).lower()]
        if unit == "months":
            return now - timedelta(days=30 * n)
        if unit == "years":
            return now - timedelta(days=365 * n)
        return now - timedelta(**{unit: n})
    return None


def epoch_ms_to_dt(ms: float | None) -> datetime | None:
    if not ms:
        return None
    try:
        return datetime.fromtimestamp(float(ms) / 1000.0, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def normalise_work_type(*values: str | None) -> str | None:
    """Board labels -> full time | part time | contract | temporary | None."""
    text = " ".join(v for v in values if v).lower()
    if not text:
        return None
    text = text.replace("_", " ").replace("-", " ")
    if re.search(r"\b(contract|contractor|fixed term|interim|freelance)\b", text):
        return "contract"
    if re.search(r"\b(temp|temporary|seasonal|casual)\b", text):
        return "temporary"
    if re.search(r"\bpart\s*time\b", text):
        return "part time"
    if re.search(r"\bfull\s*time\b", text):
        return "full time"
    return None


_UK_NATION = re.compile(r"\b(united kingdom|u\.?k\.?|great britain|england|scotland|wales|northern ireland|"
                        r"britain)\b", re.I)
_UK_CITIES = re.compile(
    r"\b(london|manchester|birmingham|leeds|glasgow|edinburgh|liverpool|bristol|sheffield|newcastle|"
    r"nottingham|leicester|cardiff|belfast|coventry|bradford|brighton|hull|plymouth|stoke|wolverhampton|"
    r"derby|southampton|portsmouth|aberdeen|dundee|swansea|milton keynes|reading|oxford|cambridge|york|"
    r"bournemouth|burnley|blackburn|worcester|kidderminster|telford|lincoln|shrewsbury|hereford|crawley|"
    r"norwich|exeter|bath|chester|gloucester|cheltenham|swindon|slough|luton|watford|croydon|guildford|"
    r"basingstoke|woking|maidstone|canterbury|ipswich|colchester|chelmsford|southend|peterborough|"
    r"northampton|bedford|st albans|stevenage|warrington|preston|blackpool|bolton|wigan|oldham|rochdale|"
    r"stockport|salford|huddersfield|wakefield|doncaster|rotherham|barnsley|middlesbrough|sunderland|"
    r"durham|carlisle|lancaster|inverness|perth|stirling|falkirk|paisley|newport|wrexham|bangor|"
    r"derry|londonderry|lisburn|surrey|kent|essex|hampshire|berkshire|hertfordshire|cheshire|lancashire|"
    r"yorkshire|merseyside|midlands|sussex|devon|cornwall|dorset|somerset|wiltshire|oxfordshire|"
    r"cambridgeshire|norfolk|suffolk|lincolnshire|nottinghamshire|derbyshire|staffordshire|shropshire|"
    r"worcestershire|warwickshire|northamptonshire|buckinghamshire|bedfordshire|cumbria|northumberland|"
    r"tyne and wear|county durham|greater manchester|west midlands|east midlands|south east|south west|"
    r"north east|north west|east anglia|home counties|thames valley|home based|homeworking|"
    r"antrim|county down|armagh|tyrone|fermanagh|londonderry|angus|fife|highland|lothian|midlothian|ayrshire|"
    r"lanarkshire|tyne & wear|"
    r"renfrewshire|aberdeenshire|moray|borders|dumfries|galloway|argyll|bute|perthshire|stirlingshire|"
    r"gwent|glamorgan|powys|dyfed|clwyd|gwynedd|ceredigion|pembrokeshire|carmarthenshire|conwy|flintshire|"
    r"denbighshire|anglesey|monmouthshire|rhondda|neath|bridgend|caerphilly|torfaen|avon|cleveland|humberside|"
    r"rutland|isle of wight|herefordshire|teesside|tyneside|wearside|bucks|beds|herts|northants|notts|lincs|"
    r"hants|cambs|oxon|worcs|staffs|lancs|yorks|leics|warks|wilts|glos|berks|channel islands|jersey|guernsey|"
    r"isle of man)\b", re.I)
# A UK-looking town in a foreign place: "Norfolk, Virginia", "Durham, NC", "Worcester, MA", "Wavre, Belgium".
_FOREIGN_TAIL = re.compile(
    r"(?:,\s*|^)(?:[A-Z]{2}|usa|united states(?: of america)?|canada|australia|new zealand|ireland|republic of "
    r"ireland|county (?:dublin|cork|galway|kildare|limerick|louth|longford|monaghan|waterford|wicklow|meath|kerry)|"
    r"india|germany|france|spain|italy|netherlands|belgium|switzerland|poland|south africa|singapore|"
    r"united arab emirates|alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|"
    r"georgia|hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maine|maryland|massachusetts|michigan|"
    r"minnesota|mississippi|missouri|montana|nebraska|nevada|new hampshire|new jersey|new mexico|new york|"
    r"north carolina|north dakota|ohio|oklahoma|oregon|pennsylvania|rhode island|south carolina|south dakota|"
    r"tennessee|texas|utah|vermont|virginia|washington|west virginia|wisconsin|wyoming|ontario|quebec|"
    r"british columbia|alberta|nova scotia|new brunswick|manitoba|saskatchewan|newfoundland)\s*$", re.I)
_UK_POSTCODE = re.compile(r"\b[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}\b")
_REMOTE = re.compile(r"\b(remote|work from home|wfh|home[- ]based|homeworking|anywhere)\b", re.I)
_UK_REMOTE_OK = re.compile(r"\b(uk[- ]based|based in the uk|uk residents?|right to work in the uk|"
                           r"must (?:be )?(?:located|reside|live) in the (?:uk|united kingdom)|"
                           r"remote \(uk\)|uk remote|remote,? uk|united kingdom \(remote\)|"
                           r"remote[^.]{0,30}\b(?:uk|united kingdom|england|scotland|wales)\b)", re.I)


def is_uk_workplace(location: str | None, description: str | None = None,
                    remote_flag: bool | None = None, country: str | None = None) -> bool:
    """UK workplace (board-stated country or UK place name), or remote and explicitly open to UK-based workers."""
    if (country or "").strip().upper() in ("GB", "UK", "GBR", "UNITED KINGDOM"):
        return True
    loc = (location or "").strip()
    if _FOREIGN_TAIL.search(loc):
        return False
    if loc and (_UK_NATION.search(loc) or _UK_CITIES.search(loc) or _UK_POSTCODE.search(loc)):
        return True
    remote = bool(remote_flag) or bool(_REMOTE.search(loc))
    if remote:
        if _UK_NATION.search(loc):
            return True
        if description and _UK_REMOTE_OK.search(description):
            return True
    return False


def clean_text(s: str | None) -> str | None:
    if s is None:
        return None
    s = re.sub(r"\s+", " ", str(s).replace("\xa0", " ")).strip()
    return s or None
