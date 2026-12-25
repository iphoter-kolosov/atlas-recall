"""Live check of shared copies. Synthetic data; needs MEKO_DATAPACK_ID of a scratch datapack.

Writes 9 records, spends 2 memory searches and 3 knowledge base searches, and removes what it wrote.
"""
import io
import json
import os
import sys
import uuid
from contextlib import redirect_stdout

from atlas_recall import cli
from atlas_recall.core import AtlasRecall, RecallError, Review, _metadata
from atlas_recall.meko import MekoStore, load_api_key

datapack = os.environ.get("MEKO_DATAPACK_ID") or sys.exit("Set MEKO_DATAPACK_ID to a scratch datapack")
os.environ["ATLAS_RECALL_LEARNINGS"] = "1"
tag = uuid.uuid4().hex[:6]
subject = f"probe:learn-{tag}"
question = f"Which port does service {tag} use?"
failed = []


class Outage(MekoStore):
    """Real Meko that stops answering at the named steps."""
    broken = ()

    def _guard(self, step):
        if step in self.broken:
            raise RecallError(f"Simulated outage of {step}")

    def add(self, text, metadata):
        self._guard("save" if metadata.get("ar") else "copy")
        return super().add(text, metadata)

    def withdraw(self, memory_id):
        self._guard("withdraw")
        return super().withdraw(memory_id)

    def promote(self, memory_id):
        self._guard("promote")
        return super().promote(memory_id)


def client(*broken):
    # A new client reads the state back from Meko, not from its own memory.
    store = Outage(load_api_key(), "atlas_recall:live", datapack=datapack)
    store.broken = broken
    return store


member = client()


def zone():
    rows = member.call("memory_get_all", promoted=True, page=1, page_size=100)["promoted_memories"]
    return {row["id"]: row["data"] for row in rows if subject in row["data"]}


def found():
    """What the agent of another datapack member gets from a knowledge base search."""
    hits = member.call("knowledgebase_search", query=question, limit=5)["results"]
    return [hit["chunk_text"] for hit in hits if subject in hit["chunk_text"]]


def mark(row):
    return _metadata(row) or _metadata(row, "ar_copy") or {}


def inventory():
    return [row for row in client().list_all() if mark(row).get("ar_subject") == subject]


def check(label, good, seen=""):
    print("ok  " if good else "FAIL", label, f"| {seen}" if seen else "")
    if not good:
        failed.append(label)


def remember(agent, port, day):
    return AtlasRecall(client(), agent).remember(subject, f"Service {tag} uses port {port}", "synthetic", day)["record"]["id"]


def share():
    output = io.StringIO()
    with redirect_stdout(output):
        code = cli.main(["share", subject])
    return code, json.loads(output.getvalue() or "{}")


def reads_show_only(port):
    reader = AtlasRecall(client(), "gemini")
    records = [r for r in reader.recall(question)["records"] if r["subject"] == subject]
    facts = [r["fact"][-4:] for r in (*records, reader.history(subject)["record"])]
    return facts == [port, port] and reader.subjects()["subjects"].count(subject) == 1


try:
    draft = remember("codex", 7001, "2026-03-01")
    Review(client()).approve(draft, "maria")
    check("switch off: a draft and its approval share nothing", not zone())
    code, result = share()
    old = result["record"]["promoted"]
    check("share publishes the approved fact, the record names the copy", code == 0 and list(zone()) == [old], zone())
    check("a knowledge base search finds it", len(found()) == 1)

    draft = remember("codex", 7002, "2026-03-05")
    try:
        Review(client("save"), learnings=True).approve(draft, "maria")
        check("a failed save fails the approval", False)
    except RecallError as exc:
        check("a failed save shares nothing and leaves no copy", list(zone()) == [old] and len(inventory()) == 2, exc)

    result = Review(client("withdraw", "promote"), learnings=True).approve(draft, "maria")
    new = result["record"]["promoted"]
    check("later failures are warnings, the approval stands",
          result["outcome"] == "approved" and len(result["warnings"]) == 2, result.get("warnings"))
    check("the new copy is still private", list(zone()) == [old] and new in {row["id"] for row in inventory()})
    check("recall, history and subjects show one record beside a private copy", reads_show_only("7002"))
    codes = [share()[0], share()[0]]
    check("two shares leave one copy with the same id", codes == [0, 0] and list(zone()) == [new], zone())
    texts = found()
    check("a knowledge base search finds only the new version", len(texts) == 1 and "7002" in texts[0])

    disputed = remember("claude", 7003, "2026-03-09")
    check("a disputed text is not shared", list(zone()) == [new])
    check("recall, history and subjects show one record beside a shared copy", reads_show_only("7002"))
    Review(client(), learnings=True).reject(disputed, "maria")
    check("the inventory holds the approved record only", len(inventory()) == 1)
finally:
    for copy in zone():
        member.withdraw(copy)
    for row in inventory():
        member.delete(row["id"], mark(row)["ar_author"])
    check("cleaned up", not zone() and not inventory() and not found())
sys.exit(bool(failed))
