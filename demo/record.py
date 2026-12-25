"""Record the demo scenario against live Meko: real MCP server processes and the real review CLI.

Synthetic data only. Needs MEKO_DATAPACK_ID of a scratch datapack; turns on documents, traces and shared copies there.
Removes the records and shared copies it created; the synthetic document, the evidence file and the decision trace stay.
Run: python3 -m demo.record demo/stand/run.json
"""

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from atlas_recall.meko import MekoStore, load_api_key

ROOT = Path(__file__).resolve().parents[1]
AGENTS = {"claude": "claude_code:orion", "codex": "codex:orion", "gemini": "gemini_cli:orion"}
RAW = "raw:orion"
QUESTION = "Who runs Orion ads?"
OLD = "Agency North runs Orion ads."
NEW = "The Agency North contract ended; Orion ads are run in-house."
RIVAL = "Agency Bluefin runs Orion ads."
DOCUMENT = ROOT / "demo" / "docs" / "orion-termination-notice.md"
EVIDENCE = "From 1 December 2026 the Orion team runs all paid advertising in-house."
SWITCHES = {"ATLAS_RECALL_DOCS": "1", "ATLAS_RECALL_TRACES": "1", "ATLAS_RECALL_LEARNINGS": "1"}
steps = []


def step(chapter: str, actor: str, call: str, result, ms: int, note: str) -> None:
    steps.append({"chapter": chapter, "actor": actor, "call": call, "result": result, "ms": ms, "note": note})
    print(len(steps), actor, call[:80], f"{ms} ms", flush=True)


def timed(function):
    start = time.monotonic()
    value = function()
    return value, round((time.monotonic() - start) * 1000)


class Agent:
    """One MCP client talking to its own atlas-recall server over stdio."""

    def __init__(self, name: str):
        self.name, self.number = name, 0
        self.process = subprocess.Popen(
            [sys.executable, "-m", "atlas_recall.server"], cwd=ROOT, text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            env={**os.environ, "ATLAS_RECALL_AGENT": AGENTS[name]})
        self._request("initialize", {"protocolVersion": "2025-06-18"})

    def _request(self, method: str, params: dict) -> dict:
        self.number += 1
        message = {"jsonrpc": "2.0", "id": self.number, "method": method, "params": params}
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()
        return json.loads(self.process.stdout.readline())["result"]

    def tool(self, chapter: str, tool: str, note: str, **arguments) -> dict:
        result, ms = timed(lambda: self._request("tools/call", {"name": tool, "arguments": arguments}))
        if result["isError"]:
            raise SystemExit(result["content"][0]["text"])
        shown = ", ".join(f"{k}={json.dumps(v)}" for k, v in arguments.items())
        step(chapter, self.name, f"{tool}({shown})", result["structuredContent"], ms, note)
        return result["structuredContent"]

    def close(self) -> None:
        self.process.stdin.close()
        self.process.wait(timeout=10)


def human(chapter: str, note: str, *arguments: str) -> None:
    done, ms = timed(lambda: subprocess.run(
        [sys.executable, "-m", "atlas_recall.cli", *arguments], cwd=ROOT,
        capture_output=True, text=True, check=True))
    step(chapter, "human", "atlas-recall " + " ".join(arguments), json.loads(done.stdout), ms, note)


def main(out: Path) -> None:
    datapack = os.environ.get("MEKO_DATAPACK_ID") or sys.exit("Set MEKO_DATAPACK_ID to a scratch datapack")
    os.environ.update(SWITCHES)  # inherited by the server and CLI processes below
    store = MekoStore(load_api_key(), RAW, datapack=datapack)
    store.add_document(DOCUMENT)

    def cleanup() -> None:
        for row in store.list_all():
            if row.get("agent_id") in (RAW, *AGENTS.values()):
                store.delete(row["id"], row["agent_id"])
        copies = store.call("memory_get_all", promoted=True, page=1, page_size=100)["promoted_memories"]
        for copy in copies:
            if "orion:ads" in copy["data"]:
                store.withdraw(copy["id"])

    agents = {}
    try:
        cleanup()
        for text in (OLD, NEW):
            store.add(text, {"ar_author": RAW})
        time.sleep(15)
        hits, ms = timed(lambda: store.search(QUESTION, 5))
        step("problem", "meko", f'memory_search("{QUESTION}")',
             [{"memory": h["memory"], "score": h.get("score")} for h in hits], ms,
             "Plain memory search. Both statements are stored; see which one comes first.")
        cleanup()

        agents = {name: Agent(name) for name in AGENTS}
        claude, codex, gemini = agents["claude"], agents["codex"], agents["gemini"]
        pause = lambda: time.sleep(10)

        first = claude.tool("share", "remember", "A new fact starts private to its author.",
                            subject="orion:ads", fact=OLD, source="kickoff notes", observed="2026-01-10")
        pause()
        codex.tool("share", "recall", "Codex cannot see it: nobody approved it yet.", query=QUESTION)
        human("share", "A human decides what the team sees.", "approve", first["record"]["id"], "--by", "reviewer")
        pause()
        codex.tool("share", "recall", "Same fact, another tool, with author and source.", query=QUESTION)

        second = claude.tool("change", "remember", "The fact changed. The correction also waits for approval.",
                             subject="orion:ads", fact=NEW, source="termination notice", observed="2026-06-20",
                             evidence=EVIDENCE)
        pause()
        codex.tool("change", "recall", "Until approval the team keeps the last approved answer.", query=QUESTION)
        human("change", "The reviewer sees the claim beside its original and the team's own document.", "pending")
        human("change", "Approval replaces the old fact and keeps it in history.",
              "approve", second["record"]["id"], "--by", "reviewer")
        pause()
        hits, ms = timed(lambda: store.call("knowledgebase_search", query=QUESTION, limit=10)["results"])
        shared = [{"chunk_text": h["chunk_text"]} for h in hits if (h.get("metadata_filters") or {}).get("memory_id")]
        step("change", "member", f'knowledgebase_search("{QUESTION}")', shared, ms,
             "The approved fact is now a shared learning: a teammate finds it without Atlas.")
        gemini.tool("change", "recall", "A third tool gets the current fact only.", query=QUESTION)
        gemini.tool("change", "history", "The old fact is still there, dated and attributed.", subject="orion:ads")

        rival = codex.tool("dispute", "remember", "Another agent disagrees. Nothing is overwritten.",
                           subject="orion:ads", fact=RIVAL, source="chat rumour", observed="2026-07-02")
        pause()
        gemini.tool("dispute", "recall", "The answer stands, with a warning that it is disputed.", query=QUESTION)
        human("dispute", "The reviewer rejects the wrong claim.", "reject", rival["record"]["id"])
        pause()
        gemini.tool("dispute", "recall", "Warning gone. The wrong claim never reached the team.", query=QUESTION)
        human("why", "Every decision is traceable: who decided what, and by which rule.", "why", "orion:ads")
    finally:
        for agent in agents.values():
            agent.close()
        cleanup()

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"recorded": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                               "steps": steps}, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
