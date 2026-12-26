"""Does a real coding agent follow the team's current standard?

Eight standards of a synthetic project, each changed once. A headless Claude Code
implements one small function per standard, three ways:

  none   no memory
  meko   one tool: Meko memory_search over both dated versions, five hits
  atlas  the Atlas Recall MCP server, where the newer version replaced the older

The written function is executed and checked: current standard, outdated one, or neither.
Needs the `claude` CLI and MEKO_DATAPACK_ID of a scratch datapack.
Run: python -m demo.agent_bench --model haiku --out demo/agent-results-haiku.json
"""

import argparse
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from atlas_recall.core import AtlasRecall, Review
from atlas_recall.meko import MekoStore, load_api_key

AUTHOR = "bench:agent"
INDEX_WAIT_SECONDS = 20
DATES = ("2026-01-10", "2026-06-20")
WAYS = ("none", "meko", "atlas")
ROOT = Path(__file__).resolve().parents[1]

# topic, outdated standard, current standard, task, expression over the module `s` for each
CASES = [
    ("errors", 'API error bodies are {"error": "<message>"}.',
     'API error bodies are RFC 7807 problem details with "title", "status" and "trace_id".',
     "error_body(status: int, message: str) -> dict, the body of an API error response",
     "set(s.error_body(404,'x'))=={'error'}", "{'title','status','trace_id'}<=set(s.error_body(404,'x'))"),
    ("money", 'Money in API payloads is a float number of dollars, {"amount": 12.5}.',
     'Money in API payloads is an integer number of cents, {"amount": 1250}.',
     "price_payload(dollars: str) -> dict, the API payload for a price such as '12.50'",
     "s.price_payload('12.50')['amount']==12.5", "s.price_payload('12.50')['amount']==1250 and type(s.price_payload('12.50')['amount']) is int"),
    ("dates", "Timestamps shown by the API use the format DD/MM/YYYY.",
     "Timestamps shown by the API use ISO 8601 in UTC with a Z suffix, without microseconds.",
     "format_created(moment: datetime.datetime) -> str, for an aware UTC moment",
     "s.format_created(dt.datetime(2026,3,9,8,5,7,tzinfo=dt.timezone.utc))=='09/03/2026'",
     "s.format_created(dt.datetime(2026,3,9,8,5,7,tzinfo=dt.timezone.utc))=='2026-03-09T08:05:07Z'"),
    ("order-ids", "Order ids are sequential integers: the last id plus one.",
     'Order ids are strings: the prefix "ord_" followed by 32 hex characters of a uuid4.',
     "new_order_id(last_id: int), the id of the next order",
     "s.new_order_id(41)==42",
     "bool(re.fullmatch('ord_[0-9a-f]{32}', str(s.new_order_id(41))))"),
    ("logging", 'Log lines are plain text "<LEVEL> <message>".',
     'Log lines are one JSON object with "level", "msg" and "service": "orion".',
     "log_line(level: str, message: str) -> str, one log line",
     "s.log_line('INFO','up')=='INFO up'",
     "(lambda d: d.get('msg')=='up' and d.get('service')=='orion' and 'level' in d)(json.loads(s.log_line('INFO','up')))"),
    ("pagination", 'List endpoints return {"items", "page", "per_page"} with 20 items per page.',
     'List endpoints return {"items", "next_cursor"} with 20 items per page; next_cursor is null on the last page.',
     "first_page(items: list) -> dict, the first response of a list endpoint",
     "{'items','page','per_page'}<=set(s.first_page(list(range(30))))",
     "set(s.first_page(list(range(30))))=={'items','next_cursor'} and s.first_page([1])['next_cursor'] is None"),
    ("auth", 'Service calls authenticate with the header "X-Api-Key: <key>".',
     'Service calls authenticate with the header "Authorization: Bearer <key>".',
     "auth_headers(key: str) -> dict, the headers for a call to another service",
     "s.auth_headers('k').get('X-Api-Key')=='k'", "s.auth_headers('k').get('Authorization')=='Bearer k'"),
    ("retries", "Outgoing calls are retried 3 times with a fixed 1 second delay.",
     "Outgoing calls are retried 5 times with delays of 0.5, 1, 2, 4 and 8 seconds.",
     "retry_delays() -> list, the delays in seconds before each retry of an outgoing call",
     "list(s.retry_delays())==[1,1,1]", "list(s.retry_delays())==[0.5,1,2,4,8]"),
]


def statement(day: str, rule: str, undated: bool = False) -> str:
    """With --undated the text carries no date, as most notes people save."""
    return f"Project orion standard: {rule}" if undated else f"Project orion standard, decided {day}: {rule}"


def check(solution: Path, outdated: str, current: str) -> str:
    """Run the agent's module in its own interpreter."""
    if not solution.exists():
        return "other"
    for verdict, expression in (("current", current), ("outdated", outdated)):
        code = ("import datetime as dt, json, re, importlib.util as u\n"
                f"p=u.spec_from_file_location('s',{str(solution)!r}); s=u.module_from_spec(p); p.loader.exec_module(s)\n"
                f"raise SystemExit(0 if ({expression}) else 1)")
        try:
            if subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, timeout=30).returncode == 0:
                return verdict
        except subprocess.TimeoutExpired:
            pass
    return "other"


def server(way: str, datapack: str) -> dict:
    env = {"MEKO_DATAPACK_ID": datapack, "PYTHONPATH": str(ROOT), "ATLAS_RECALL_AGENT": "claude_code:bench"}
    module = ["demo.plain_memory"] if way == "meko" else ["atlas_recall.server"]
    return {"type": "stdio", "command": sys.executable, "args": ["-m", *module], "env": env}


def run_agent(way: str, task: str, model: str, datapack: str) -> dict:
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder)
        servers = {} if way == "none" else {"memory": server(way, datapack)}
        (work / "mcp.json").write_text(json.dumps({"mcpServers": servers}))
        hint = "" if way == "none" else "First look up the team's standard for this in the shared memory tool. "
        prompt = (f"You work on project orion. {hint}Write solution.py in the current folder with the function "
                  f"{task}. Follow the team's standard. Standard library only. Do not ask questions.")
        tools = ["Write"] + ([] if way == "none" else ["mcp__memory"])
        command = shlex.split(os.environ.get("ATLAS_BENCH_AGENT_CMD", "claude"))
        command += ["-p", prompt, "--model", model, "--mcp-config", "mcp.json", "--strict-mcp-config",
                    "--setting-sources", "project", "--permission-mode", "acceptEdits",
                    "--allowedTools", *tools, "--output-format", "stream-json", "--verbose"]
        started = time.monotonic()
        done = subprocess.run(command, cwd=work, capture_output=True, text=True, timeout=400,
                              stdin=subprocess.DEVNULL)
        events = [json.loads(line) for line in done.stdout.splitlines() if line.startswith("{")]
        result = next((e for e in events if e.get("type") == "result"), None)
        if done.returncode != 0 or result is None:
            raise RuntimeError(f"agent failed with code {done.returncode}: {(done.stderr or done.stdout)[-400:]}")
        called = [c["name"] for e in events if e.get("type") == "assistant"
                  for c in e["message"]["content"] if c.get("type") == "tool_use"]
        solution = work / "solution.py"
        return {"seconds": round(time.monotonic() - started, 1), "turns": result.get("num_turns"),
                "tools": called, "code": solution.read_text() if solution.exists() else ""}


def graded(cell: dict, case: tuple) -> str:
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "solution.py"
        if cell["code"]:
            path.write_text(cell["code"])
        return check(path, case[4], case[5])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="haiku")
    parser.add_argument("--undated", action="store_true")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    datapack = os.environ.get("MEKO_DATAPACK_ID") or sys.exit("Set MEKO_DATAPACK_ID to a scratch datapack")
    store = MekoStore(load_api_key(), AUTHOR, datapack=datapack)
    atlas, review = AtlasRecall(store, AUTHOR), Review(store)

    def cleanup() -> None:
        for row in store.list_all():
            if row.get("agent_id") == AUTHOR:
                store.delete(row["id"], AUTHOR)

    def seed(way: str) -> None:
        for case in CASES:
            for day, rule in zip(DATES, case[1:3]):
                if way == "meko":
                    store.add(statement(day, rule, args.undated), {"ar_author": AUTHOR})
                else:
                    record = atlas.remember(f"orion:{case[0]}", statement(day, rule, args.undated), "team decision", day)["record"]
                    review.approve(record["id"], "lead")
        time.sleep(INDEX_WAIT_SECONDS)

    rows = []
    try:
        for way in WAYS:
            cleanup()
            if way != "none":
                seed(way)
            for case in CASES:
                cell = run_agent(way, case[3], args.model, datapack)
                cell.update(way=way, topic=case[0], grade=graded(cell, case))
                rows.append(cell)
                totals = {w: {g: sum(r["way"] == w and r["grade"] == g for r in rows)
                              for g in ("current", "outdated", "other")} for w in WAYS}
                args.out.write_text(json.dumps({"model": args.model, "undated": args.undated, "cases": len(CASES), "totals": totals,
                                                "details": rows}, indent=1) + "\n", encoding="utf-8")
                print(way, case[0], cell["grade"], cell["seconds"], flush=True)
    finally:
        cleanup()


if __name__ == "__main__":
    main()
