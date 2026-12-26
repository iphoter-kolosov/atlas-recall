"""The control for demo/agent_bench.py: Meko memory_search as it is, behind one MCP tool."""

import json
import os
import sys

from atlas_recall.meko import MekoStore, load_api_key

TOOL = {"name": "search_team_memory", "description": "Search the team's shared memory for decisions and standards.",
        "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}


def main() -> None:
    store = MekoStore(load_api_key(), "bench:plain-reader", datapack=os.environ.get("MEKO_DATAPACK_ID"))
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        method, params = request.get("method"), request.get("params") or {}
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion"), "capabilities": {"tools": {}},
                      "serverInfo": {"name": "plain-memory", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [TOOL]}
        elif method == "tools/call":
            hits = store.search(params["arguments"]["query"], 5)
            result = {"content": [{"type": "text", "text": json.dumps(
                [{"memory": h.get("memory"), "score": h.get("score")} for h in hits], ensure_ascii=False)}]}
        else:
            result = {}
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)


if __name__ == "__main__":
    main()
