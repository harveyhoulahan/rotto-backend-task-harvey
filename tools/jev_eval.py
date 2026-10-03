"""
Offline dedupe calibration with Jev (TypeSafe System One). Not part of the crawler: no model calls happen
in `make crawl`. This samples candidate pairs near the decision boundary, asks Jev typed questions, stores
the labels, and reports precision/recall of the deterministic rule at several thresholds.

    JEV_API_KEY=… DATABASE_URL=… .venv/bin/python tools/jev_eval.py --n 200
    .venv/bin/python tools/jev_eval.py --report          # re-score stored labels without new calls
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


def pair_state(a: dict, b: dict) -> str:
    def fmt(r):
        return (f"Board: {r['source']}\nTitle: {r['title']}\nCompany: {r.get('company')}\nLocation: {r.get('location')}\n"
                f"Salary: {r.get('salary_min')}-{r.get('salary_max')} {r.get('salary_period') or ''}\n"
                f"Description: {(r.get('description') or '')[:2500]}")
    return "LISTING A\n" + fmt(a) + "\n\nLISTING B\n" + fmt(b)


def ask_jev(client, state: str) -> dict:
    from typesafe_sdk import Choice
    questions = {
        "same_job": Choice("Are listings A and B advertisements for the same job vacancy (same employer, same role, "
                           "same workplace), even if worded differently or posted via an agency?", ["yes", "no"]),
        "same_employer": Choice("Do A and B describe a role at the same end employer?", ["yes", "no"]),
        "same_location": Choice("Are A and B for the same workplace location?", ["yes", "no"]),
    }
    r = client.system_one(state=state, questions=questions)
    return {k: {c: float(p) for c, p in r.answers[k].probabilities.items()} for k in questions}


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
    from typesafe_sdk import TypeSafeClient
    key = os.getenv("JEV_API_KEY")
    if not key:
        sys.exit("JEV_API_KEY not set")
    client = TypeSafeClient(api_key=key, model=os.getenv("JEV_MODEL", "jev"))
    store = Store(settings().database_url)
    done = set()
    if os.path.exists(LABELS):
        done = {json.loads(l)["pair"] for l in open(LABELS, encoding="utf-8")}
    os.makedirs("analysis", exist_ok=True)
    with open(LABELS, "a", encoding="utf-8") as fh:
        for a, b, sim in sample_pairs(store, n):
            pid = hashlib.sha1(f"{min(a['id'], b['id'])}|{max(a['id'], b['id'])}".encode()).hexdigest()[:16]
            if pid in done:
                continue
            answers = ask_jev(client, pair_state(a, b))
            rec = {"pair": pid, "a": a["id"], "b": b["id"], "sim": round(sim, 4),
                   "rule": dedupe.is_duplicate(a, b), "jev": answers}
            fh.write(json.dumps(rec) + "\n")
            print(f"{a['id']} ~ {b['id']} sim={sim:.3f} rule={rec['rule']} jev_same={answers['same_job']['yes']:.2f}")
    store.close()


def report(threshold: float = 0.7) -> None:
    recs = [json.loads(l) for l in open(LABELS, encoding="utf-8")]
    truth = {r["pair"]: r["jev"]["same_job"]["yes"] >= threshold for r in recs}
    tp = sum(1 for r in recs if r["rule"] and truth[r["pair"]])
    fp = sum(1 for r in recs if r["rule"] and not truth[r["pair"]])
    fn = sum(1 for r in recs if not r["rule"] and truth[r["pair"]])
    p = tp / (tp + fp) if tp + fp else 0.0
    rc = tp / (tp + fn) if tp + fn else 0.0
    print(f"{len(recs)} labelled pairs (Jev P(same) >= {threshold}): precision {p:.3f} recall {rc:.3f} tp={tp} fp={fp} fn={fn}")
    for lo in (0.80, 0.84, 0.86, 0.88, 0.90, 0.92, 0.94):
        pred = {r["pair"]: r["sim"] >= lo for r in recs}
        tp = sum(1 for k in pred if pred[k] and truth[k]); fp = sum(1 for k in pred if pred[k] and not truth[k])
        fn = sum(1 for k in pred if not pred[k] and truth[k])
        print(f"  sim >= {lo:.2f}: precision {tp / (tp + fp) if tp + fp else 0:.3f} recall {tp / (tp + fn) if tp + fn else 0:.3f}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=100)
    ap.add_argument("--report", action="store_true")
    args = ap.parse_args()
    report() if args.report else label(args.n)
