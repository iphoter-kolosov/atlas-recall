import json
import unittest

from atlas_recall.core import AtlasRecall, RecallError, Review
from atlas_recall.ledger import MekoLedger
from tests.fakes import FakeStore

KEY = "orion:ads"


class FakeConversations(FakeStore):
    def __init__(self):
        super().__init__()
        self.turns = {}
        self.fail = False

    def call(self, tool, **args):
        if self.fail:
            raise RecallError("Meko is down")
        if tool == "conversation_create":
            self.turns.setdefault(args["session_id"], [])
            return {"id": args["session_id"]}
        if tool == "conversation_add_message":
            self.turns[args["conversation_id"]].append(args)
            return {"status": "accepted"}
        return {"messages": self.turns[args["conversation_id"]]}


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.store = FakeConversations()
        self.ledger = MekoLedger(self.store)
        self.one = AtlasRecall(self.store, "a", self.ledger)
        self.two = AtlasRecall(self.store, "b", self.ledger)
        self.review = Review(self.store, self.ledger)

    def test_why_tells_the_whole_story_of_a_subject(self):
        draft = self.one.remember(KEY, "Run by North", "brief", "2026-03-01")["record"]
        self.review.approve(draft["id"], "maria")
        self.two.remember(KEY, "Run in-house", "memo", "2026-03-05")
        self.two.remember(KEY, "Run by South", "old mail", "2025-01-01")
        self.review.reject(self.review.pending()[0]["id"], "maria")
        story = self.ledger.why(KEY)["decisions"]
        self.assertEqual([(d["outcome"], d["actor"]) for d in story], [
            ("stored", "a"), ("approved", "maria"), ("conflict", "b"), ("stale_rejected", "b"),
            ("rejected", "maria")])
        self.assertTrue(all(d["rule"] and d["at"] for d in story))

    def test_a_trace_never_contains_a_private_fact_or_its_source(self):
        self.one.remember(KEY, "Secret budget is 900", "private-note", "2026-03-01")
        written = json.dumps(self.store.turns)
        self.assertNotIn("900", written)
        self.assertNotIn("private-note", written)

    def test_repeating_a_known_fact_costs_no_turn(self):
        self.one.remember(KEY, "Run by North", "brief", "2026-03-01")
        self.one.remember(KEY, "Run by North", "brief", "2026-03-01")
        self.assertEqual(len(self.ledger.why(KEY)["decisions"]), 1)

    def test_a_lost_trace_does_not_undo_the_decision(self):
        self.store.fail = True
        with self.assertLogs("atlas_recall.ledger", "WARNING"):
            result = self.one.remember(KEY, "Run by North", "brief", "2026-03-01")
        self.assertEqual(result["outcome"], "stored")
        self.assertEqual(len(self.store.rows), 1)
