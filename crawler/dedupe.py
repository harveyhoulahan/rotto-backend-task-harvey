"""Cross-board duplicate linking.

Candidates come from two generators: rows sharing a normalised company, and nearest neighbours in
embedding space (MiniLM over title + company + location + description). Each candidate pair is scored
on description similarity (embedding cosine, falling back to hashed n-gram cosine and simhash), title
similarity, company and location agreement and salary consistency. Accepted pairs are unioned; a
component's canonical id is its earliest-seen member, so canonical ids are stable across runs.
"""
from __future__ import annotations

import hashlib
import math
import re
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC

_WORD = re.compile(r"[a-z0-9][a-z0-9+#.]*")
_COMPANY_NOISE = re.compile(r"\b(ltd|limited|plc|llp|llc|inc|incorporated|group|holdings|uk|the|co|company|"
                            r"recruitment|recruiting|resourcing|consulting|solutions|services|international)\b")
_TITLE_NOISE = re.compile(r"\b(m/f/d|f/m/x|urgent|hiring now|new|immediate start)\b")
_STOP = frozenset("the and for with you our are will this that have from your work team can all more has been being "
                  "their they them its were was not but out job role who what when where how why should would could "
                  "may about into over under after before during between through per each any we us an a of to in on "
                  "at by is it as or be if".split())
_SENIORITY = {"senior": "snr", "sr": "snr", "snr": "snr", "junior": "jnr", "jr": "jnr", "jnr": "jnr",
              "lead": "lead", "principal": "principal", "head": "head", "staff": "staff", "trainee": "jnr",
              "graduate": "jnr"}
DIMS = 1 << 20


def norm_company(s: str | None) -> str:
    if not s:
        return ""
    s = s.lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = _COMPANY_NOISE.sub(" ", s)
    return " ".join(s.split())


def norm_title(s: str | None) -> str:
    if not s:
        return ""
    s = _TITLE_NOISE.sub(" ", s.lower())
    s = re.sub(r"[^a-z0-9+# ]+", " ", s)
    return " ".join(_SENIORITY.get(w, w) for w in s.split() if w not in _STOP)


def tokens(text: str | None) -> list[str]:
    return [t for t in _WORD.findall((text or "").lower()) if t not in _STOP]


def jaccard(a: Iterable[str], b: Iterable[str]) -> float:
    sa, sb = set(a), set(b)
    return len(sa & sb) / len(sa | sb) if sa and sb else 0.0


def _h64(s: str) -> int:
    return int.from_bytes(hashlib.blake2b(s.encode("utf-8"), digest_size=8).digest(), "big")


def simhash64(text: str | None, shingle: int = 3) -> int | None:
    toks = tokens(text)
    if len(toks) < shingle + 2:
        return None
    v = [0] * 64
    for i in range(len(toks) - shingle + 1):
        h = _h64(" ".join(toks[i:i + shingle]))
        for b in range(64):
            v[b] += 1 if (h >> b) & 1 else -1
    out = sum(1 << b for b in range(64) if v[b] > 0)
    return out - (1 << 63) if out >= (1 << 63) else out


def hamming(a: int, b: int) -> int:
    return ((a ^ b) & ((1 << 64) - 1)).bit_count()


def hashed_vector(text: str | None) -> dict[int, float]:
    toks = tokens(text)
    counts: dict[int, int] = defaultdict(int)
    for i, t in enumerate(toks):
        counts[_h64(t) % DIMS] += 1
        if i + 1 < len(toks):
            counts[_h64(t + " " + toks[i + 1]) % DIMS] += 1
    vec = {k: 1.0 + math.log(c) for k, c in counts.items()}
    norm = math.sqrt(sum(w * w for w in vec.values()))
    return {k: w / norm for k, w in vec.items()} if norm else {}


def cosine(a: dict[int, float], b: dict[int, float]) -> float:
    if len(b) < len(a):
        a, b = b, a
    return sum(w * b.get(k, 0.0) for k, w in a.items())


def dense_cosine(a, b) -> float:
    return float(sum(x * y for x, y in zip(a, b, strict=False)))


class UnionFind:
    def __init__(self):
        self.parent: dict[str, str] = {}

    def find(self, x: str) -> str:
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


_LOC_GENERIC = frozenset("united kingdom uk england scotland wales northern ireland great britain greater area city "
                         "county north south east west central upon on the and region metropolitan borough "
                         "district".split())
_NATION_TOWNS = {
    "scotland": frozenset("edinburgh glasgow aberdeen dundee inverness perth stirling paisley livingston falkirk ayr "
                          "kilmarnock dunfermline cumbernauld hamilton motherwell greenock kirkcaldy".split()),
    "wales": frozenset("cardiff swansea newport wrexham bangor barry neath bridgend llanelli caerphilly cwmbran "
                       "merthyr rhondda pontypridd aberystwyth carmarthen".split()),
    "ireland": frozenset("belfast derry londonderry lisburn newry armagh bangor craigavon ballymena "
                         "newtownabbey".split()),
}
_NATION_OF = {t: n for n, ts in _NATION_TOWNS.items() for t in ts}
_REMOTE = re.compile(r"\b(remote|home[- ]based|work from home|wfh|nationwide|anywhere in the uk|across the uk"
                     r"|multiple locations)\b")
_ENGLISH_TOWNS = frozenset("london manchester birmingham leeds liverpool sheffield bristol newcastle nottingham "
                           "leicester coventry bradford southampton portsmouth plymouth reading brighton oxford "
                           "cambridge york derby stoke wolverhampton sunderland norwich exeter hull milton keynes "
                           "luton bolton bournemouth peterborough swindon northampton ipswich warrington slough "
                           "gloucester watford blackpool preston middlesbrough huddersfield oldham stockport telford "
                           "chelmsford basingstoke maidstone colchester crawley guildford doncaster rotherham wigan "
                           "salford".split())
_POSTCODE = re.compile(r"^[a-z]{1,2}\d[a-z\d]?$|^\d[a-z]{2}$")


_OUTWARD = re.compile(r"^[a-z]{1,2}\d[a-z\d]?$")


def _loc_parts(row: dict) -> tuple[set[str], set[str], set[str]]:
    """(town tokens from the first comma-separated part, all tokens, outward postcode codes)."""
    loc = row.get("location") or ""
    toks = tokens(loc)
    clean = lambda s: {t for t in tokens(s) if t not in _LOC_GENERIC and not _POSTCODE.match(t)}  # noqa: E731
    return clean(loc.split(",")[0]), clean(loc), {t for t in toks if _OUTWARD.match(t)}


def _same_loc(a: dict, b: dict) -> bool | None:
    """None when either side has no usable location; True when the towns agree (or one town sits inside the
    other's full location) and any postcode districts agree; False when towns or districts are known and differ."""
    ta, fa, pa = _loc_parts(a)
    tb, fb, pb = _loc_parts(b)
    if pa and pb and not pa & pb:
        return False
    if _nation_conflict(a, tb) or _nation_conflict(b, ta):
        return False
    if not ta or not tb:
        return _town_in_text(a, tb) if tb else _town_in_text(b, ta) if ta else None
    return bool(ta & tb) or ta <= fb or tb <= fa


def _town_in_text(generic: dict, towns: set[str]) -> bool | None:
    """A listing with no town of its own matches a town elsewhere only if its text names that town or says the role
    is remote or nationwide; a multi-site employer's generic advert is otherwise a different workplace."""
    text = (generic.get("description") or "").lower()
    if not text:
        return None
    if _REMOTE.search(text):
        return None
    return bool(towns & set(re.findall(r"[a-z]+", text)))


def _nation_conflict(row: dict, other_towns: set[str]) -> bool:
    """One side names a nation (Scotland, Wales, Northern Ireland) and the other a known town outside it."""
    words = set(tokens(row.get("location")))
    nations = {n for n in _NATION_TOWNS if n in words} - ({"ireland"} if "northern" not in words else set())
    if "england" in words:
        nations.add("england")
    if not nations or not other_towns:
        return False
    known = {_NATION_OF.get(t, "england") for t in other_towns if t in _NATION_OF or t in _ENGLISH_TOWNS}
    return bool(known) and not known & nations


def _salary_conflict(a: dict, b: dict) -> bool:
    if a.get("salary_period") and b.get("salary_period") and a["salary_period"] != b["salary_period"]:
        return True
    lo_a, hi_a = a.get("salary_min"), a.get("salary_max")
    lo_b, hi_b = b.get("salary_min"), b.get("salary_max")
    if None in (lo_a, hi_a, lo_b, hi_b):
        return False
    lo_a, hi_a, lo_b, hi_b = float(lo_a), float(hi_a), float(lo_b), float(hi_b)
    if hi_a >= lo_b and hi_b >= lo_a:
        return False
    gap = max(lo_b - hi_a, lo_a - hi_b)
    return gap > 0.25 * max(hi_a, hi_b, 1.0)


def text_similarity(a: dict, b: dict) -> float:
    """Embedding cosine when both rows have one, else hashed n-gram cosine (simhash near-match counts as 0.95)."""
    ea, eb = a.get("embedding"), b.get("embedding")
    if ea and eb:
        return dense_cosine(ea, eb)
    da, db = a.get("description"), b.get("description")
    if not da or not db:
        return 0.0
    sa, sb = a.get("simhash"), b.get("simhash")
    if sa is not None and sb is not None and hamming(sa, sb) <= 4:
        return 0.95
    va = a.get("_vec") or hashed_vector(da)
    vb = b.get("_vec") or hashed_vector(db)
    a["_vec"], b["_vec"] = va, vb
    return cosine(va, vb)


_QUALIFIERS = frozenset("snr jnr lead head principal trainee apprentice graduate day days night nights evening "
                        "evenings weekend weekends morning mornings part full time temp temporary permanent contract "
                        "enterprise smb mid market midmarket remote hybrid onsite shunter driver assistant manager "
                        "director".split())


_ROLE_NOUNS = frozenset("leader officer manager assistant executive director engineer developer analyst consultant "
                        "coordinator administrator operative technician nurse teacher driver chef cleaner advisor "
                        "adviser specialist associate supervisor partner apprentice intern trainee receptionist "
                        "accountant architect designer scientist surveyor electrician plumber mechanic labourer "
                        "porter barista waiter pharmacist dentist doctor solicitor paralegal lawyer recruiter agent "
                        "clerk planner buyer controller handler practitioner therapist carer worker operator fitter "
                        "welder inspector auditor kitchen bar floor waiting housekeeping reception warehouse sales "
                        "marketing finance hr".split())


_HARD_QUALIFIERS = frozenset("day days night nights evening evenings weekend weekends morning mornings snr jnr lead "
                             "head principal staff maestro apprentice part full".split())


def title_conflict(ta: str, tb: str, strict: bool = True) -> bool:
    """A qualifier or number on one side only (shift, seniority, segment, level), or different role nouns, means a
    different role, not a reworded copy. With strict=False only shifts, seniority, numbers and role nouns count, for
    pairs whose descriptions are near-identical (so part/full time or remote/hybrid wording may differ, but any
    grade word never does: those are different vacancies)."""
    sa, sb = set(ta.split()), set(tb.split())
    quals = _QUALIFIERS if strict else _HARD_QUALIFIERS
    if any(t in quals or t.isdigit() for t in sa ^ sb):
        return True
    ra, rb = sa & _ROLE_NOUNS, sb & _ROLE_NOUNS
    return bool(ra and rb and not ra & rb)


def title_similarity(ta: str, tb: str) -> float:
    """Jaccard over role-bearing tokens: qualifiers and numbers are judged by title_conflict instead."""
    sa, sb = set(ta.split()), set(tb.split())
    if sa == sb:
        return 1.0
    core = lambda s: {t for t in s if t not in _QUALIFIERS and not t.isdigit()}  # noqa: E731
    ca, cb = core(sa), core(sb)
    return jaccard(ca, cb) if ca and cb else jaccard(sa, sb)


def decide(a: dict, b: dict, *, t_same_company: float = 0.86, t_cross_company: float = 0.94,
           t_unknown_company: float = 0.90, title_floor: float = 0.7) -> dict | None:
    """Evidence dict {sim, title_sim, rule} when a and b are the same job, else None."""
    if a["id"] == b["id"]:
        return None
    ca, cb = norm_company(a.get("company")), norm_company(b.get("company"))
    ta, tb = norm_title(a.get("title")), norm_title(b.get("title"))
    same_title = bool(ta) and set(ta.split()) == set(tb.split())
    title_sim = title_similarity(ta, tb)
    if _salary_conflict(a, b) or _same_loc(a, b) is False:
        return None
    if not a.get("description") or not b.get("description"):
        return {"sim": None, "title_sim": title_sim, "rule": "same company, title and town, no text"} \
            if ca and ca == cb and same_title else None
    sim = text_similarity(a, b)
    near_identical = sim >= 0.95 and bool(ca) and ca == cb
    titles_ok = same_title or (title_sim >= title_floor and not title_conflict(ta, tb, strict=not near_identical))
    if not titles_ok:
        return None
    ev = {"sim": round(sim, 4), "title_sim": round(title_sim, 3)}
    if ca and cb and ca == cb:
        if sim >= t_same_company:
            return {**ev, "rule": f"same company, text >= {t_same_company:.2f}"}
        if sim >= 0.80 and same_title:
            return {**ev, "rule": "same company and title, text >= 0.80"}
        return None
    if ca and cb:
        if sim >= t_cross_company:
            return {**ev, "rule": f"different company names, text >= {t_cross_company:.2f}"}
        if (sim >= 0.85 and same_title and a.get("source") and b.get("source") and a["source"] != b["source"]
                and _same_loc(a, b) is True):
            return {**ev, "rule": "other board, same title and town, text >= 0.85"}
        return None
    return {**ev, "rule": f"company unknown, text >= {t_unknown_company:.2f}"} if sim >= t_unknown_company else None


def is_duplicate(a: dict, b: dict, **thresholds) -> bool:
    return decide(a, b, **thresholds) is not None


def candidate_pairs(rows: list[dict], focus: set[str] | None = None, neighbours: dict[str, list[str]] | None = None):
    """Yield (a, b) candidates: same normalised company, same normalised title, simhash band, or ANN neighbour."""
    by_id = {r["id"]: r for r in rows}
    buckets: dict[tuple, list[dict]] = defaultdict(list)
    for r in rows:
        c = norm_company(r.get("company"))
        if c:
            buckets[("c", c)].append(r)
        t = norm_title(r.get("title"))
        if t:
            buckets[("t", t)].append(r)
        sh = r.get("simhash")
        if sh is not None:
            u = sh & ((1 << 64) - 1)
            for band in range(4):
                buckets[("s", band, (u >> (16 * band)) & 0xFFFF)].append(r)
    seen: set[tuple[str, str]] = set()

    def emit(a, b):
        key = (a["id"], b["id"]) if a["id"] < b["id"] else (b["id"], a["id"])
        if key[0] != key[1] and key not in seen:
            seen.add(key)
            return True
        return False

    for members in buckets.values():
        if len(members) < 2 or len(members) > 500:
            continue
        if focus is not None:
            focal = [m for m in members if m["id"] in focus]
            others = members
            for a in focal:
                for b in others:
                    if emit(a, b):
                        yield a, b
        else:
            for i in range(len(members)):
                for j in range(i + 1, len(members)):
                    if emit(members[i], members[j]):
                        yield members[i], members[j]
    for jid, nbrs in (neighbours or {}).items():
        a = by_id.get(jid)
        if not a:
            continue
        for nid in nbrs:
            b = by_id.get(nid)
            if b and emit(a, b):
                yield a, b


def assign_canonical(rows: list[dict], pairs: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
    """Union existing groups with new pairs; return (canonical_id, id) changes."""
    uf = UnionFind()
    for r in rows:
        if r.get("canonical_job_id"):
            uf.union(r["canonical_job_id"], r["id"])
    for a, b in pairs:
        uf.union(a, b)
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        groups[uf.find(r["id"])].append(r)
    changes = []
    for members in groups.values():
        canon = min(members, key=lambda r: (r.get("first_seen_at") or 0, r["id"]))["id"]
        for r in members:
            if r.get("canonical_job_id") != canon:
                changes.append((canon, r["id"]))
    for r in rows:
        r.pop("_vec", None)
    return changes


def link_with_evidence(rows: list[dict], focus: set[str] | None = None, neighbours: dict[str, list[str]] | None = None,
                       **thresholds) -> tuple[list[tuple[str, str]], list[dict]]:
    links = []
    for a, b in candidate_pairs(rows, focus, neighbours):
        ev = decide(a, b, **thresholds)
        if ev:
            links.append({"a": a["id"], "b": b["id"], **ev})
    return assign_canonical(rows, [(k["a"], k["b"]) for k in links]), links


def link(rows: list[dict], focus: set[str] | None = None, neighbours: dict[str, list[str]] | None = None,
         **thresholds) -> list[tuple[str, str]]:
    return link_with_evidence(rows, focus, neighbours, **thresholds)[0]


def nearest_neighbours(ids: list[str], matrix, focus_ids: list[str], k: int = 15,
                       floor: float = 0.80) -> dict[str, list[str]]:
    """Brute-force cosine neighbours (unit vectors) for the focus rows against every live row."""
    import numpy as np
    if not ids or not focus_ids:
        return {}
    index = {jid: i for i, jid in enumerate(ids)}
    out: dict[str, list[str]] = {}
    rows = [index[j] for j in focus_ids if j in index]
    for start in range(0, len(rows), 512):
        chunk = rows[start:start + 512]
        sims = matrix[chunk] @ matrix.T
        for r, i in enumerate(chunk):
            s = sims[r]
            top = np.argpartition(-s, min(k, len(s) - 1))[:k + 1]
            out[ids[i]] = [ids[j] for j in top if j != i and s[j] >= floor]
    return out


def run(store, run_id: int, embedder=None, *, full: bool = False, log=print) -> int:
    """Embed rows that need it, link duplicates for rows touched this run (or all with full=True)."""
    if embedder is not None:
        while True:
            batch = store.rows_needing_embedding(256)
            if not batch:
                break
            from .embed import text_for
            vecs = embedder.encode([text_for(r) for r in batch])
            store.set_embeddings([(v, r["id"]) for r, v in zip(batch, vecs, strict=True)])
    rows = store.live_for_dedupe()
    focus = None if full else store.touched_ids(run_id)
    if focus is not None and not focus:
        return 0
    neighbours = None
    with_emb = [r for r in rows if r.get("embedding")]
    if with_emb and (focus is None or any(r["id"] in focus for r in with_emb)):
        import numpy as np
        ids = [r["id"] for r in with_emb]
        matrix = np.asarray([r["embedding"] for r in with_emb], dtype=np.float32)
        focus_ids = ids if focus is None else [i for i in ids if i in focus]
        neighbours = nearest_neighbours(ids, matrix, focus_ids)
    changes, links = link_with_evidence(rows, focus, neighbours)
    n = store.set_canonical(changes)
    from datetime import datetime
    store.save_links(links, run_id, datetime.now(UTC))
    log(f"dedupe: {len(rows)} live rows, {len(with_emb)} embedded, {len(focus) if focus else len(rows)} focus, "
        f"{len(links)} links, {n} canonical assignments updated")
    return n
