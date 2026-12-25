"""Benchmark: does the top answer reflect the latest fact? Raw Meko search vs Atlas Recall.

Synthetic data only. Costs 2 memory searches per case. Removes what it created.
Run: python3 demo/bench.py [--out results.json]
"""

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from atlas_recall.core import AtlasRecall, Review  # noqa: E402
from atlas_recall.meko import MekoStore, load_api_key  # noqa: E402

AGENT = "bench:atlas-recall"
INDEX_WAIT_SECONDS = 8
# (old fact, newer fact, question, word that only the old answer has, word that only the new one has)
CASES = [
    ("Ads for {p} are run by Northwind.", "The Northwind contract ended; {p} ads are run in-house.", "Who runs the ads for {p}?", "run by Northwind", "in-house"),
    ("{p} is deployed from the main branch.", "{p} is now deployed only from the release branch.", "Which branch is {p} deployed from?", "main branch", "release branch"),
    ("The {p} database is MySQL.", "{p} migrated its database to Postgres.", "What database does {p} use?", "is MySQL", "Postgres"),
    ("{p} support email is handled by Dana.", "Lee took over {p} support email from Dana.", "Who handles support email for {p}?", "handled by Dana", "Lee took over"),
    ("{p} tests run with Jest.", "{p} switched its tests to Vitest.", "Which test runner does {p} use?", "with Jest", "Vitest"),
    ("The {p} API rate limit is 100 requests per minute.", "The {p} API rate limit was raised to 500 requests per minute.", "What is the API rate limit of {p}?", "is 100 requests", "500 requests"),
    ("{p} is hosted on Heroku.", "{p} moved from Heroku to Fly.io.", "Where is {p} hosted?", "is hosted on Heroku", "Fly.io"),
    ("Invoices for {p} are sent on the 1st.", "Invoices for {p} are now sent on the 15th.", "When are invoices for {p} sent?", "the 1st", "15th"),
    ("{p} uses npm for packages.", "{p} replaced npm with pnpm.", "Which package manager does {p} use?", "uses npm", "pnpm"),
    ("The {p} launch date is March 3.", "The {p} launch was postponed to April 21.", "When does {p} launch?", "March 3", "April 21"),
    ("{p} payments go through PayPal.", "{p} dropped PayPal and takes payments through Stripe.", "Which payment provider does {p} use?", "go through PayPal", "Stripe"),
    ("The {p} on-call engineer is Sam.", "Priya is the {p} on-call engineer now.", "Who is on call for {p}?", "is Sam", "Priya"),
    ("{p} logs are kept for 30 days.", "{p} log retention was cut to 7 days.", "How long are {p} logs kept?", "30 days", "7 days"),
    ("The {p} mobile app supports Android 9 and newer.", "The {p} mobile app now requires Android 12.", "What is the minimum Android version for {p}?", "Android 9", "Android 12"),
    ("{p} reviews need one approval.", "{p} reviews now need two approvals.", "How many approvals does a {p} review need?", "one approval", "two approvals"),
    ("The {p} default currency is USD.", "{p} changed its default currency to EUR.", "What is the default currency of {p}?", "is USD", "EUR"),
    ("{p} backups run weekly.", "{p} backups were changed to run nightly.", "How often do {p} backups run?", "weekly", "nightly"),
    ("The {p} docs live in Notion.", "The {p} docs were moved into the repository.", "Where are the {p} docs?", "in Notion", "into the repository"),
    ("{p} ships free delivery over 50 euros.", "{p} raised the free delivery threshold to 80 euros.", "From what order value is delivery free at {p}?", "over 50", "80 euros"),
    ("The {p} login uses passwords.", "{p} login switched to passkeys only.", "How do users log in to {p}?", "uses passwords", "passkeys"),
]


def is_current(text: str, old_marker: str, new_marker: str) -> bool:
    return new_marker.casefold() in text.casefold() and not text.casefold().startswith(old_marker.casefold())


def run() -> dict:
    key = load_api_key()
    store = MekoStore(key, AGENT)
    atlas, review = AtlasRecall(store, AGENT), Review(store)
    cases = [(f"bench{n}:fact", f"Project-{n:02d}", case) for n, case in enumerate(CASES)]

    def cleanup() -> None:
        for row in store.list_all():
            if row.get("agent_id") == AGENT:
                store.delete(row["id"], AGENT)

    results = []
    try:
        # Phase 1: raw Meko — both facts stored, take the top search hit.
        for subject, project, (old, new, *_rest) in cases:
            for fact in (old, new):
                store.add(fact.format(p=project), {"ar_author": AGENT, "bench": subject})
        time.sleep(INDEX_WAIT_SECONDS)
        for subject, project, (_, _, question, old_marker, new_marker) in cases:
            hits = store.search(question.format(p=project), 5)
            top = hits[0]["memory"] if hits else ""
            results.append({"case": subject, "question": question.format(p=project), "raw_top": top,
                            "raw_current": is_current(top, old_marker, new_marker)})
        cleanup()

        # Phase 2: the same facts through Atlas Recall, approved by a reviewer.
        for subject, project, (old, new, *_rest) in cases:
            for fact, observed in ((old, "2026-01-10"), (new, "2026-06-20")):
                record = atlas.remember(subject, fact.format(p=project), "bench", observed)["record"]
                review.approve(record["id"], "bench")
        time.sleep(INDEX_WAIT_SECONDS)
        for row, (_, project, (_, _, question, old_marker, new_marker)) in zip(results, cases):
            found = atlas.recall(question.format(p=project), limit=1)["records"]
            top = found[0]["fact"] if found else ""
            row.update(atlas_top=top, atlas_current=is_current(top, old_marker, new_marker))
    finally:
        cleanup()

    return {
        "cases": len(results),
        "raw_meko_current": sum(r["raw_current"] for r in results),
        "atlas_recall_current": sum(r["atlas_current"] for r in results),
        "details": results,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path)
    out = parser.parse_args().out
    summary = run()
    if out:
        out.write_text(json.dumps(summary, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k != "details"}))
