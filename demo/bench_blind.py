"""Unseen cases, written by another model that never saw this code.

Three ways to answer the same question over the same facts:
  raw      first Meko search hit
  newest   the most recently written fact among the first five Meko hits
  atlas    first Atlas Recall answer
Graded by exact text: current / outdated / other. Costs 2 memory searches per case.
Atlas gets a project:topic key per fact; plain search does not use keys.
Run: python3 -m demo.bench_blind demo/blind-cases-en.json --out demo/blind-results-en.json
"""

import argparse
import json
import re
import subprocess
import time
from pathlib import Path

from atlas_recall.core import AtlasRecall, Review
from atlas_recall.meko import MekoStore, load_api_key

AGENT = "bench:atlas-recall"
INDEX_WAIT_SECONDS = 15


def slug(text: str) -> str:
    return re.sub(r"[^\w]+", "-", text.casefold()).strip("-")


def grade(answer: str, case: dict) -> str:
    return "current" if answer == case["new"] else "outdated" if answer == case["old"] else "other"


def run(cases: list[dict]) -> list[dict]:
    store = MekoStore(load_api_key(), AGENT)
    atlas, review = AtlasRecall(store, AGENT), Review(store)

    def cleanup() -> None:
        for row in store.list_all():
            if row.get("agent_id") == AGENT:
                store.delete(row["id"], AGENT)

    rows = [{"project": c["project"], "topic": c["topic"], "question": c["question"]} for c in cases]
    order = {}
    try:
        cleanup()
        for case in cases:
            for age in ("old", "new"):
                order[case[age]] = len(order)
                store.add(case[age], {"ar_author": AGENT})
        time.sleep(INDEX_WAIT_SECONDS)
        for row, case in zip(rows, cases):
            hits = [h["memory"] for h in store.search(case["question"], 5)]
            row["raw_top"] = hits[0] if hits else ""
            row["newest_top"] = max(hits, key=lambda text: order.get(text, -1), default="")
        cleanup()
        print("plain search done", flush=True)

        for number, case in enumerate(cases, 1):
            subject = f"{slug(case['project'])}:{slug(case['topic'])}"
            for age, observed in (("old", "2026-01-10"), ("new", "2026-06-20")):
                record = atlas.remember(subject, case[age], "bench", observed)["record"]
                review.approve(record["id"], "bench")
            print(f"written {number}/{len(cases)}", flush=True)
        time.sleep(INDEX_WAIT_SECONDS)
        for row, case in zip(rows, cases):
            found = atlas.recall(case["question"], limit=1)["records"]
            row["atlas_top"] = found[0]["fact"] if found else ""
    finally:
        cleanup()

    for row, case in zip(rows, cases):
        for way in ("raw", "newest", "atlas"):
            row[way] = grade(row[f"{way}_top"], case)
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    rows = run(json.loads(args.cases.read_text(encoding="utf-8")))
    totals = {way: {kind: sum(r[way] == kind for r in rows) for kind in ("current", "outdated", "other")}
              for way in ("raw", "newest", "atlas")}
    commit = subprocess.run(["git", "log", "-1", "--format=%h", "--", "atlas_recall"],
                            capture_output=True, text=True).stdout.strip()
    args.out.write_text(json.dumps({"cases": len(rows), "code": commit, "totals": totals, "details": rows},
                                   indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(totals))
