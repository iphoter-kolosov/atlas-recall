"""Live check of decision traces and stored originals. Synthetic data; needs MEKO_DATAPACK_ID of a scratch datapack. Uses 4 turns."""
import json
import os
import sys
import time
import uuid

from atlas_recall.core import AtlasRecall, Review
from atlas_recall.ledger import LEDGER_AGENT, MekoLedger
from atlas_recall.meko import MekoStore, load_api_key

datapack = os.environ.get("MEKO_DATAPACK_ID") or sys.exit("Set MEKO_DATAPACK_ID to a scratch datapack")
subject = f"probe:ledger-{uuid.uuid4().hex[:6]}"
store = MekoStore(load_api_key(), "atlas_recall:live", datapack=datapack)
ledger = MekoLedger(store)
review = Review(store, ledger)
draft = AtlasRecall(store, "codex", ledger).remember(subject, "Deploys from main", "synthetic", "2026-03-01",
                                                       evidence="release.md: we deploy from main")["record"]
shown = next(item for item in review.pending() if item["id"] == draft["id"])
print("reviewer sees:", shown.get("evidence_text") or shown.get("evidence_error"))
shared = review.approve(draft["id"], "maria")["record"]
challenge = AtlasRecall(store, "claude", ledger).remember(subject, "Deploys from release", "synthetic", "2026-03-05")
review.reject(challenge["record"]["id"], "maria") if challenge["record"] else sys.exit("no challenge record")
# A new client proves that the story is read back from Meko, not from memory.
reader = MekoLedger(MekoStore(load_api_key(), "atlas_recall:live", datapack=datapack))
# Meko accepts a turn first and shows it a little later.
for _ in range(6):
    story = reader.why(subject)
    if len(story["decisions"]) == 4:
        break
    time.sleep(2)
print(json.dumps(story, indent=1))
outcomes = [item["outcome"] for item in story["decisions"]]
store.delete(shared["id"], shared["author"])
# Meko extracts memories from turns; they carry no Atlas metadata, but they use up quota.
conversation = store.call("conversation_create", agent_id=LEDGER_AGENT, title="cleanup", session_id=f"atlas-recall/{subject}")["id"]
print(store.call("memory_delete_all", conversation_id=conversation, agent_id=LEDGER_AGENT))
sys.exit(shown.get("evidence_text") != "release.md: we deploy from main" or outcomes != ["stored", "approved", "conflict", "rejected"])
