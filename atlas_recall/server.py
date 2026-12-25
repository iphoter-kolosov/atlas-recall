"""Line-delimited JSON-RPC on stdin/stdout. Only agent operations are exported."""

import json
import os
import sys
from typing import TextIO

from . import __version__
from .core import AtlasRecall, RecallError, SUBJECT_PATTERN, required
from .ledger import MekoLedger
from .meko import MekoStore, load_api_key

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SUBJECT = {"type": "string", "pattern": f"^{SUBJECT_PATTERN}$",
           "description": "Reuse a lowercase area:thing key from subjects."}
TEXT = {"type": "string", "minLength": 1}


def traces_enabled() -> bool:
    """Off by default: Meko's free tier has a lifetime limit on conversation turns."""
    return os.environ.get("ATLAS_RECALL_TRACES", "") == "1"


def _tool(name: str, description: str, properties: dict, mandatory: list[str]) -> dict:
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties,
                            "required": mandatory, "additionalProperties": False}}


TOOLS = {
    tool["name"]: tool for tool in [
        _tool("remember", "Store a sourced fact for review. Check outcome and conflicts.", {
            "subject": SUBJECT, "fact": TEXT, "source": TEXT,
            "observed": {"type": "string", "format": "date",
                         "description": "YYYY-MM-DD, defaults to today in UTC."},
            "evidence": {**TEXT, "description": "The passage of the original that supports the fact. The reviewer sees it. "
                                                "Everyone on the Meko account can read it, so leave out secrets."},
        }, ["subject", "fact", "source"]),
        _tool("recall", "Resolve search hits to current visible records with conflict warnings. Earlier versions: history.", {
            "query": TEXT, "limit": {"type": "integer", "minimum": 1, "default": 5},
        }, ["query"]),
        _tool("history", "Read the visible record, its prior versions and open conflicts.",
              {"subject": SUBJECT}, ["subject"]),
        _tool("subjects", "List visible subject keys and conflict warnings.", {}, []),
    ]
}


def _call(recall: AtlasRecall, params: dict) -> dict:
    name = params.get("name")
    args = params.get("arguments", {})
    if not isinstance(name, str) or name not in TOOLS:
        raise RecallError("Unknown Atlas Recall tool")
    schema = TOOLS[name]["inputSchema"]
    if (not isinstance(args, dict) or args.keys() - schema["properties"].keys()
            or set(schema["required"]) - args.keys() or any(v is None for v in args.values())):
        raise RecallError("Invalid tool arguments. Check the tool input schema")
    handlers = {"remember": recall.remember, "recall": recall.recall,
                "history": recall.history, "subjects": recall.subjects}
    return handlers[name](**args)


def _error(request_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def dispatch(request: dict, recall: AtlasRecall) -> dict | None:
    if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
            or not isinstance(request.get("method"), str)):
        return _error(None, -32600, "Invalid Request")
    if "id" not in request:
        # Never dispatch a write sent as a notification.
        return None
    request_id = request["id"]
    if type(request_id) not in (int, str):
        return _error(None, -32600, "Invalid Request")
    method = request["method"]
    params = request.get("params", {})
    if not isinstance(params, dict):
        return _error(request_id, -32602, "Invalid params")
    if method == "initialize":
        version = params.get("protocolVersion")
        result = {
            "protocolVersion": version if version in VERSIONS else VERSIONS[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "atlas-recall", "version": __version__},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": list(TOOLS.values())}
    elif method == "tools/call":
        try:
            value = _call(recall, params)
            result = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}],
                      "structuredContent": value, "isError": False}
        except RecallError as exc:
            result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
    else:
        return _error(request_id, -32601, "Method not found")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def serve(recall: AtlasRecall, stdin: TextIO, stdout: TextIO) -> None:
    for line in stdin:
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            reply = _error(None, -32700, "Parse error")
        else:
            try:
                reply = dispatch(message, recall)
            except Exception:
                # A traceback or a raw exception can include a fact or a token.
                request_id = message.get("id") if isinstance(message, dict) else None
                reply = _error(request_id, -32603, "Internal error")
        if reply is not None:
            print(json.dumps(reply, separators=(",", ":")), file=stdout, flush=True)


def main() -> int:
    try:
        agent = required(os.environ.get("ATLAS_RECALL_AGENT"), "ATLAS_RECALL_AGENT")
        store = MekoStore(load_api_key(), agent, datapack=os.environ.get("MEKO_DATAPACK_ID"))
        recall = AtlasRecall(store, agent, MekoLedger(store) if traces_enabled() else None)
        serve(recall, sys.stdin, sys.stdout)
    except RecallError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
