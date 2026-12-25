"""Run from the checkout with python3 -m demo.seed. Writes synthetic records to Meko."""

import sys

from atlas_recall.core import AtlasRecall, RecallError
from atlas_recall.meko import MekoStore, load_api_key


def main() -> int:
    key = load_api_key()
    subject = "atlas-demo:moon-orchard-ads"
    for author, fact, day in [
        ("demo:finch", "Paper Kite runs the Moon Orchard ads.", "2026-03-01"),
        ("demo:finch", "Moon Orchard now runs ads in-house.", "2026-03-08"),
        ("demo:wren", "Cloud Canoe runs the Moon Orchard ads.", "2026-03-09"),
    ]:
        recall = AtlasRecall(MekoStore(key, author), author)
        result = recall.remember(subject, fact, "Synthetic demo brief", day)
        print(result["outcome"], result["record"]["id"])
    print("Inspect with atlas-recall pending. No facts were approved by this script.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RecallError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
