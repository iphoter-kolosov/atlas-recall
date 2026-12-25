"""Human review commands and the atlas-recall entry point."""

import argparse
import json
import os
import sys
from pathlib import Path

from . import server
from .core import RecallError, Review
from .ledger import MekoLedger
from .meko import MekoStore, load_api_key


def learnings_enabled() -> bool:
    """Off by default: a copy is one more write on the free tier, and every datapack member can read it."""
    if os.environ.get("ATLAS_RECALL_LEARNINGS", "") != "1":
        return False
    if not os.environ.get("MEKO_DATAPACK_ID"):
        raise RecallError("ATLAS_RECALL_LEARNINGS=1 needs MEKO_DATAPACK_ID, the datapack whose members may read approved facts")
    return True


def documents_enabled() -> bool:
    """Off by default: each pending fact costs one knowledge base search."""
    if os.environ.get("ATLAS_RECALL_DOCS", "") != "1":
        return False
    if not os.environ.get("MEKO_DATAPACK_ID"):
        raise RecallError("ATLAS_RECALL_DOCS=1 needs MEKO_DATAPACK_ID, the datapack that holds the team documents")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="atlas-recall")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("serve", help="Run the stdio MCP server (default)")
    commands.add_parser("pending", help="Show private drafts and open conflicts")
    approve = commands.add_parser("approve", help="Publish a pending fact as shared")
    approve.add_argument("id")
    approve.add_argument("--by", default="human", help="Reviewer name")
    reject = commands.add_parser("reject", help="Discard a pending fact")
    reject.add_argument("id")
    reject.add_argument("--by", default="human", help="Reviewer name")
    share = commands.add_parser("share", help="Publish an approved fact to the datapack, or finish an interrupted publication")
    share.add_argument("subject")
    document = commands.add_parser("add-document", help="Put a team file into the datapack knowledge base")
    document.add_argument("path", type=Path)
    why = commands.add_parser("why", help="Show the decisions behind a subject")
    why.add_argument("subject")
    args = parser.parse_args(argv)
    if args.command in (None, "serve"):
        return server.main()

    try:
        store = MekoStore(load_api_key(), "atlas_recall:review", datapack=os.environ.get("MEKO_DATAPACK_ID"))
        ledger = MekoLedger(store)
        review = Review(store, ledger if server.traces_enabled() else None, learnings_enabled(), documents_enabled())
        if args.command == "add-document":
            result = store.add_document(args.path)
        elif args.command == "why":
            result = ledger.why(args.subject)
        elif args.command == "pending":
            result = review.pending()
        elif args.command == "approve":
            result = review.approve(args.id, args.by)
        elif args.command == "share":
            result = review.share(args.subject)
        else:
            result = review.reject(args.id, args.by)
    except RecallError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    for warning in result.get("warnings", []) if isinstance(result, dict) else []:
        print(f"Warning: {warning}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
