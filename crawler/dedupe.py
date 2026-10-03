"""Cross-board duplicate linking: company blocking, title Jaccard, simhash and hashed-vector cosine, union-find."""
from __future__ import annotations

import hashlib
import math
import re
from collections import defaultdict
from typing import Iterable

_WORD = re.compile(r"[a-z0-9][a-z0-9+#.]*")
_COMPANY_NOISE = re.compile(r"\b(ltd|limited|plc|llp|llc|inc|incorporated|group|holdings|uk|the|co|company|"
                            r"recruitment|recruiting|resourcing|consulting|solutions|services|international)\b")
_TITLE_NOISE = re.compile(r"\b(m/f/d|f/m/x|urgent|hiring now|new|immediate start|\(.*?\))\b")
_STOP = frozenset("the and for with you our are will this that have from your work team can all more has been "
                  "being their they them its were was not but out job role who what when where how why should would "
                  "could may about into over under after before during between through per each any we us "
                  "an a of to in on at by is it as or be if".split())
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
    return " ".join(w for w in s.split() if w not in _STOP)


def tokens(text: str | None) -> list[str]:
    return [t for t in _WORD.findall((text or "").lower()) if t not in _STOP]


def jaccard(a: Iterable[str], b: Iterable[str]) -> float:
    sa, sb = set(a), set(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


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
    out = 0
    for b in range(64):
        if v[b] > 0:
            out |= 1 << b
    return out - (1 << 63) if out >= (1 << 63) else out


def hamming(a: int, b: int) -> int:
    return bin((a ^ b) & ((1 << 64) - 1)).count("1")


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


def is_duplicate(a: dict, b: dict, *, title_jaccard: float, desc_cosine: float, simhash_bits: int) -> bool:
    if a["id"] == b["id"]:
        return False
    ca, cb = norm_company(a.get("company")), norm_company(b.get("company"))
    if ca and cb and ca != cb:
        return False
    tj = jaccard(norm_title(a.get("title")).split(), norm_title(b.get("title")).split())
    da, db = a.get("description"), b.get("description")
    if da and db:
        sa, sb = a.get("simhash"), b.get("simhash")
        near_text = sa is not None and sb is not None and hamming(sa, sb) <= simhash_bits
        if not near_text:
            va = a.get("_vec") or hashed_vector(da)
            vb = b.get("_vec") or hashed_vector(db)
            a["_vec"], b["_vec"] = va, vb
            near_text = cosine(va, vb) >= desc_cosine
        if near_text and (tj >= title_jaccard or (ca and ca == cb)):
            return True
        if ca and ca == cb and tj >= 0.9 and _same_loc(a, b) and cosine(
                a.get("_vec") or hashed_vector(da), b.get("_vec") or hashed_vector(db)) >= 0.5:
            return True
        return False
    return bool(ca and ca == cb and tj >= 0.9 and _same_loc(a, b))


def _same_loc(a: dict, b: dict) -> bool:
    la = tokens(a.get("location"))[:2]
    lb = tokens(b.get("location"))[:2]
    return bool(la) and la == lb


def link(rows: list[dict], *, title_jaccard=0.5, desc_cosine=0.80, simhash_bits=6) -> list[tuple[str, str]]:
    """Returns (canonical_id, id) pairs whose canonical assignment changed."""
    uf = UnionFind()
    by_company: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_company[norm_company(r.get("company"))].append(r)

    def consider(cands: list[dict]):
        buckets: dict[tuple, list[dict]] = defaultdict(list)
        for r in cands:
            nt = norm_title(r.get("title"))
            buckets[("t", nt)].append(r)
            sh = r.get("simhash")
            if sh is not None:
                u = sh & ((1 << 64) - 1)
                for band in range(4):
                    buckets[("s", band, (u >> (16 * band)) & 0xFFFF)].append(r)
        seen_pairs = set()
        for members in buckets.values():
            if len(members) < 2 or len(members) > 400:
                continue
            for i in range(len(members)):
                for j in range(i + 1, len(members)):
                    a, b = members[i], members[j]
                    key = (a["id"], b["id"]) if a["id"] < b["id"] else (b["id"], a["id"])
                    if key in seen_pairs or uf.find(a["id"]) == uf.find(b["id"]):
                        continue
                    seen_pairs.add(key)
                    if is_duplicate(a, b, title_jaccard=title_jaccard, desc_cosine=desc_cosine,
                                    simhash_bits=simhash_bits):
                        uf.union(a["id"], b["id"])

    for company, members in by_company.items():
        if company:
            consider(members)
    anon = by_company.get("", [])
    if anon:
        consider(anon + [r for c, ms in by_company.items() if c for r in ms if r.get("simhash") is not None][:20000])

    groups: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        groups[uf.find(r["id"])].append(r)
    changes: list[tuple[str, str]] = []
    for members in groups.values():
        canon = min(members, key=lambda r: (r.get("first_seen_at") or 0, r["id"]))["id"]
        for r in members:
            if r.get("canonical_job_id") != canon:
                changes.append((canon, r["id"]))
    for r in rows:
        r.pop("_vec", None)
    return changes
