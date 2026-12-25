"""Tokens, latency and answers of one model given three kinds of memory, over the same unseen cases.

  journal  no memory service: the whole dated project journal goes into the prompt
  meko     the five hits of Meko memory_search, as the tool returns them
  atlas    the reply of Atlas Recall recall() with its default limit
The model must copy the sentence that answers the question; graded by exact text.
Context tokens are counted with tiktoken o200k_base. Costs 2 memory searches and 3 model calls per case.
Needs tiktoken, MEKO_DATAPACK_ID of a scratch datapack and ATLAS_BENCH_MODEL_CMD: a command that reads the
prompt on stdin and prints the answer of the model. Raw rows are saved after every case.
Run: python -m demo.bench_cost demo/blind-cases-en.json --out demo/cost-results.json
"""

import argparse
import json
import os
import shlex
import statistics
import subprocess
import sys
import time
from pathlib import Path

import tiktoken

from atlas_recall.core import AtlasRecall, Review
from atlas_recall.meko import MekoStore, load_api_key
from demo.bench_blind import AGENT, INDEX_WAIT_SECONDS, slug

MODEL = os.environ.get("ATLAS_BENCH_MODEL", "gpt-6-luna")
MODEL_ATTEMPTS = 3
WAYS = ("journal", "meko", "atlas")
DATES = ("2026-01-10", "2026-06-20")
TASK = """You are a coding agent. Answer the question using only the project memory below.
Reply with exactly one sentence copied verbatim from the memory: the one that answers the question as of today.
No quotes, no explanation.

Question: {question}

Project memory:
{context}
"""


def ask(prompt: str) -> tuple[str, float, str]:
    command = shlex.split(os.environ.get("ATLAS_BENCH_MODEL_CMD", ""))
    if not command:
        sys.exit("Set ATLAS_BENCH_MODEL_CMD to a command that reads a prompt on stdin")
    for attempt in range(1, MODEL_ATTEMPTS + 1):
        started = time.monotonic()
        done = subprocess.run(command, input=prompt, capture_output=True, text=True, timeout=400)
        if done.returncode == 0 and done.stdout.strip():
            return done.stdout.strip(), time.monotonic() - started, MODEL
        if attempt == MODEL_ATTEMPTS:
            raise RuntimeError(f"model command failed with code {done.returncode}: {done.stderr[-300:]}")


def grade(answer: str, case: dict) -> str:
    text = " ".join(answer.strip().strip('"').casefold().split()).rstrip(".")
    for kind, fact in (("current", case["new"]), ("outdated", case["old"])):
        if " ".join(fact.casefold().split()).rstrip(".") == text:
            return kind
    return "other"


def timed(step) -> tuple[object, float]:
    started = time.monotonic()
    value = step()
    return value, time.monotonic() - started


def collect(cases: list[dict], datapack: str) -> list[dict]:
    """The context each way would hand to the model, with the time it took to fetch."""
    store = MekoStore(load_api_key(), AGENT, datapack=datapack)
    atlas, review = AtlasRecall(store, AGENT), Review(store)

    def cleanup() -> None:
        for row in store.list_all():
            if row.get("agent_id") == AGENT:
                store.delete(row["id"], AGENT)

    rows = [{"question": c["question"]} for c in cases]
    journal = "\n".join(f"{day} [{c['project']}] {c[age]}"
                        for age, day in zip(("old", "new"), DATES) for c in cases)
    try:
        cleanup()
        for case in cases:
            for age in ("old", "new"):
                store.add(case[age], {"ar_author": AGENT})
        time.sleep(INDEX_WAIT_SECONDS)
        for row, case in zip(rows, cases):
            hits, seconds = timed(lambda: store.search(case["question"], 5))
            row["journal"] = {"context": journal, "fetch_s": 0.0}
            row["meko"] = {"context": json.dumps(hits, ensure_ascii=False), "fetch_s": seconds}
        cleanup()
        print("plain search done", flush=True)
        for number, case in enumerate(cases, 1):
            subject = f"{slug(case['project'])}:{slug(case['topic'])}"
            for age, day in zip(("old", "new"), DATES):
                record = atlas.remember(subject, case[age], "bench", day)["record"]
                review.approve(record["id"], "bench")
            print(f"written {number}/{len(cases)}", flush=True)
        time.sleep(INDEX_WAIT_SECONDS)
        # A new client, as after an agent restart: the first recall has to read every record.
        reader = AtlasRecall(MekoStore(load_api_key(), AGENT, datapack=datapack), AGENT)
        for row, case in zip(rows, cases):
            reply, seconds = timed(lambda: reader.recall(case["question"]))
            row["atlas"] = {"context": json.dumps(reply, ensure_ascii=False), "fetch_s": seconds}
    finally:
        cleanup()
    return rows


def summary(rows: list[dict]) -> dict:
    result = {}
    for way in WAYS:
        cells = [row[way] for row in rows]
        result[way] = {
            **{kind: sum(c["grade"] == kind for c in cells) for kind in ("current", "outdated", "other")},
            "context_tokens_median": statistics.median(c["tokens"] for c in cells),
            "fetch_s_median": round(statistics.median(c["fetch_s"] for c in cells), 2),
            "fetch_s_first": round(cells[0]["fetch_s"], 2),
            "model_s_median": round(statistics.median(c["model_s"] for c in cells), 2),
        }
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    datapack = os.environ.get("MEKO_DATAPACK_ID") or sys.exit("Set MEKO_DATAPACK_ID to a scratch datapack")
    cases = json.loads(args.cases.read_text(encoding="utf-8"))
    encoding = tiktoken.get_encoding("o200k_base")
    ask("Reply with: ready")  # fail before spending Meko quota
    rows = collect(cases, datapack)
    for number, (row, case) in enumerate(zip(rows, cases), 1):
        for way in WAYS:
            cell = row[way]
            answer, seconds, used = ask(TASK.format(question=case["question"], context=cell["context"]))
            cell.update(tokens=len(encoding.encode(cell["context"])), answer=answer, model_s=seconds,
                        grade=grade(answer, case), used=used)
        args.out.write_text(json.dumps({"model": MODEL, "cases": number, "details": rows[:number]},
                                       indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"asked {number}/{len(cases)}", flush=True)
    totals = summary(rows)
    args.out.write_text(json.dumps({"model": MODEL, "cases": len(rows), "totals": totals, "details": rows},
                                   indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(totals))


if __name__ == "__main__":
    main()
