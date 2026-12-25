"""Live check of the knowledge base path. Synthetic data; needs MEKO_DATAPACK_ID of a scratch datapack.

Uploads two files (they stay: a repeat does not upload them again), writes 2 records, spends 2 knowledge base
searches and rejects what it wrote.
"""
import json
import os
import sys
import uuid
from pathlib import Path

from atlas_recall.core import AtlasRecall, Review
from atlas_recall.meko import MekoStore, load_api_key

datapack = os.environ.get("MEKO_DATAPACK_ID") or sys.exit("Set MEKO_DATAPACK_ID to a scratch datapack")
tag = uuid.uuid4().hex[:6]


def client(agent):
    return MekoStore(load_api_key(), agent, datapack=datapack)


for name in ("orion-termination-notice.md", "atlas-release-checklist.md"):
    print(json.dumps(client("atlas_recall:review").add_document(Path(__file__).parent / "docs" / name)))

subjects = {
    f"probe-{tag}:ads": "Orion runs all paid advertising in-house since December 2026",
    f"probe-{tag}:release": "Atlas service production releases are cut from the release branch",
}
written = [AtlasRecall(client("codex:live"), "codex:live").remember(key, fact, "synthetic")["record"]["id"]
           for key, fact in subjects.items()]
failed = []
try:
    pending = {r["subject"]: r for r in Review(client("atlas_recall:review"), documents=True).pending()
               if r["id"] in written}
    for subject, expected in zip(subjects, ("in-house", "Tuesdays")):
        record = pending[subject]
        found = record.get("documents", [])
        good = bool(found) and expected in found[0]["passage"]
        print("ok  " if good else "FAIL", subject, "|", record.get("documents_error") or
              [(hit["score"], hit["passage"][:60]) for hit in found])
        if not good:
            failed.append(subject)
finally:
    review = Review(client("atlas_recall:review"))
    for memory_id in written:
        review.reject(memory_id)
sys.exit(bool(failed))
