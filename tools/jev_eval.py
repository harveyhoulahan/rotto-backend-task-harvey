"""
Offline calibration and QA with Jev (TypeSafe System One). Not part of the crawler: `make crawl` makes no model
calls. This samples candidate pairs near the dedupe decision boundary and asks Jev typed questions, stores the
labels, reports precision/recall of the deterministic rule, and separately QA-samples stored rows field by field.

    JEV_API_KEY=… .venv/bin/python tools/jev_eval.py --n 200      # label pairs
    .venv/bin/python tools/jev_eval.py --report                     # score stored labels, no calls
    JEV_API_KEY=… .venv/bin/python tools/jev_eval.py --qa --n 50   # field QA
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from crawler import dedupe  # noqa: E402
from crawler.config import settings  # noqa: E402
from crawler.db import Store  # noqa: E402

LABELS = os.path.join("analysis", "dedupe_labels.jsonl")
QA = os.path.join("analysis", "field_qa.jsonl")
YES_NO = {"yes": "The statement holds.", "no": "The statement does not hold."}


def client():
    from typesafe_sdk import TypeSafeClient
    key = os.getenv("JEV_API_KEY")
    if not key:
        sys.exit("JEV_API_KEY not set")
    return TypeSafeClient(api_key=key, model=os.getenv("JEV_MODEL", "jev-latest"))


def ask(cl, state: str, questions: dict[str, str]) -> dict[str, float]:
    from typesafe_sdk import Choice
    typed = {k: Choice(instructions=v, criteria=YES_NO) for k, v in questions.items()}
    res = cl.system_one(state=state, questions=typed)
    return {k: float(res.choices[k].probabilities.get("yes", 0.0)) for k in questions}


def fmt(r: dict) -> str:
    return (f"Board: {r['source']}\nTitle: {r['title']}\nCompany: {r.get('company')}\nLocation: {r.get('location')}\n"
            f"Work type: {r.get('work_type')}\n"
            f"Salary: {r.get('salary_min')}-{r.get('salary_max')} {r.get('salary_period') or ''}\n"
            f"Posted: {r.get('posted_at')}\nDescription:\n{(r.get('description') or '')[:2500]}")


PAIR_QUESTIONS = {
    "same_job": "Listings A and B advertise the same job vacancy: same end employer, same role, same workplace, "
                "even if worded differently or posted through a recruitment agency.",
    "same_employer": "Listings A and B are for a role at the same end employer.",
    "same_location": "Listings A and B are for the same workplace location.",
}
FIELD_QUESTIONS = {
    "uk_workplace": "The job has a UK workplace, or is a remote role explicitly open to UK-based workers.",
    "work_type_ok": "The stored work type matches the description (full time, part time, contract, temporary) or is "
                    "correctly empty when the description does not say.",
    "salary_ok": "The stored salary amounts and period match the description, or are correctly empty when no "
                 "salary is stated.",
    "description_clean": "The description contains only the job advert text, with no navigation, cookie or "
                         "sign-in boilerplate.",
    "title_company_ok": "The stored title and company agree with the description.",
}


def sample_pairs(store: Store, n: int) -> list[tuple[dict, dict, float]]:
    rows = [r for r in store.live_for_dedupe() if r.get("description")]
    random.seed(7)
    out = []
    for a, b in dedupe.candidate_pairs(rows):
        sim = dedupe.text_similarity(a, b)
        if 0.6 <= sim <= 0.99:
            out.append((a, b, sim))
    random.shuffle(out)
    return out[:n]


def label(n: int) -> None:
    cl = client()
    store = Store(settings().database_url)
    done = set()
    if os.path.exists(LABELS):
        done = {json.loads(line)["pair"] for line in open(LABELS, encoding="utf-8")}
    os.makedirs("analysis", exist_ok=True)
    with open(LABELS, "a", encoding="utf-8") as fh:
        for a, b, sim in sample_pairs(store, n):
            pid = hashlib.sha1(f"{min(a['id'], b['id'])}|{max(a['id'], b['id'])}".encode()).hexdigest()[:16]
            if pid in done:
                continue
            answers = ask(cl, "LISTING A\n" + fmt(a) + "\n\nLISTING B\n" + fmt(b), PAIR_QUESTIONS)
            rec = {"pair": pid, "a": a["id"], "b": b["id"], "sim": round(sim, 4), "rule": dedupe.is_duplicate(a, b),
                   "jev": answers}
            fh.write(json.dumps(rec) + "\n")
            print(f"{a['id']} ~ {b['id']} sim={sim:.3f} rule={rec['rule']} jev_same={answers['same_job']:.2f}")
    store.close()


LINKS = os.path.join("analysis", "link_labels.jsonl")


def label_links(n: int) -> None:
    """Precision of the links actually made: a random sample of current dedupe_links, judged by Jev."""
    cl = client()
    store = Store(settings().database_url)
    with store.conn.cursor() as cur:
        cur.execute("SELECT a, b, sim, rule FROM dedupe_links ORDER BY random() LIMIT %s", (n,))
        links = cur.fetchall()
        cur.execute("SELECT * FROM jobs WHERE id = ANY(%s)", ([x for k in links for x in (k["a"], k["b"])],))
        rows = {r["id"]: r for r in cur.fetchall()}
    os.makedirs("analysis", exist_ok=True)
    yes = 0
    with open(LINKS, "a", encoding="utf-8") as fh:
        for link in links:
            a, b = rows.get(link["a"]), rows.get(link["b"])
            if not a or not b:
                continue
            answers = ask(cl, "LISTING A\n" + fmt(a) + "\n\nLISTING B\n" + fmt(b), PAIR_QUESTIONS)
            same = answers["same_job"] >= 0.7
            yes += same
            rec = {"a": a["id"], "b": b["id"], "sim": link["sim"], "rule": link["rule"], "jev": answers}
            fh.write(json.dumps(rec) + "\n")
            if not same:
                side = lambda j: f"{j['title'][:40]} @ {j.get('company')} [{j.get('location')}]"  # noqa: E731
                print(f"FP? {a['id']} ~ {b['id']} sim={link['sim']:.2f} jev={answers['same_job']:.2f} | "
                      f"{side(a)} vs {side(b)}")
    print(f"{len(links)} links judged, {yes} same job -> precision {yes / max(1, len(links)):.3f}")
    store.close()


def report(threshold: float = 0.7) -> None:
    recs = [json.loads(line) for line in open(LABELS, encoding="utf-8")]
    store = Store(settings().database_url)
    rows = {r["id"]: r for r in store.live_for_dedupe()}
    store.close()
    for r in recs:
        if r["a"] in rows and r["b"] in rows:
            r["rule"] = dedupe.is_duplicate(rows[r["a"]], rows[r["b"]])
    truth = {r["pair"]: r["jev"]["same_job"] >= threshold for r in recs}

    def prf(pred):
        tp = sum(1 for k in pred if pred[k] and truth[k])
        fp = sum(1 for k in pred if pred[k] and not truth[k])
        fn = sum(1 for k in pred if not pred[k] and truth[k])
        return tp / (tp + fp) if tp + fp else 0.0, tp / (tp + fn) if tp + fn else 0.0, tp, fp, fn

    p, rc, tp, fp, fn = prf({r["pair"]: r["rule"] for r in recs})
    print(f"{len(recs)} labelled pairs, Jev P(same) >= {threshold} as truth ({sum(truth.values())} positives)")
    print(f"  rule:        precision {p:.3f} recall {rc:.3f} (tp={tp} fp={fp} fn={fn})")
    for lo in (0.80, 0.84, 0.86, 0.88, 0.90, 0.92, 0.94):
        p, rc, *_ = prf({r["pair"]: r["sim"] >= lo for r in recs})
        print(f"  sim >= {lo:.2f}: precision {p:.3f} recall {rc:.3f}")


def qa(n: int) -> None:
    cl = client()
    store = Store(settings().database_url)
    with store.conn.cursor() as cur:
        cur.execute("SELECT * FROM jobs WHERE removed_at IS NULL ORDER BY random() LIMIT %s", (n,))
        rows = cur.fetchall()
    os.makedirs("analysis", exist_ok=True)
    flagged = 0
    with open(QA, "a", encoding="utf-8") as fh:
        for r in rows:
            answers = ask(cl, fmt(r), FIELD_QUESTIONS)
            bad = [k for k, p in answers.items() if p < 0.5]
            flagged += bool(bad)
            fh.write(json.dumps({"id": r["id"], "answers": answers, "flags": bad}) + "\n")
            if bad:
                print(f"{r['id']}: {bad} | {r['title'][:50]} @ {r.get('company')} [{r.get('location')}] "
                      f"wt={r.get('work_type')} "
                      f"sal={r.get('salary_min')}-{r.get('salary_max')} {r.get('salary_period')}")
    print(f"{len(rows)} rows checked, {flagged} flagged -> {QA}")
    store.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=100)
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--qa", action="store_true")
    ap.add_argument("--links", action="store_true", help="judge a random sample of current links")
    args = ap.parse_args()
    if args.report:
        report()
    elif args.qa:
        qa(args.n)
    elif args.links:
        label_links(args.n)
    else:
        label(args.n)
