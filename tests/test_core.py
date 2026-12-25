import json
import unittest
from datetime import datetime, timezone

from atlas_recall.core import AtlasRecall, RecallError, Review
from tests.fakes import FakeStore, brief

KEY = "orion:ads"
DAY = "2026-03-08"


class RulesTest(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.alice = AtlasRecall(self.store, "a")
        self.bob = AtlasRecall(self.store, "b")
        self.eve = AtlasRecall(self.store, "e")
        self.review = Review(self.store)

    def draft(self):
        return self.alice.remember(KEY, "North", "brief", DAY)["record"]

    def shared(self):
        return self.review.approve(self.draft()["id"], "Sam")["record"]

    def test_exactly_named_project_outranks_a_lookalike_hit(self):
        self.alice.remember("b2:ads", "Project-02 ads are run in-house", "memo", DAY)
        self.alice.remember("b3:ads", "Project-03 ads are run by Agency", "memo", DAY)
        self.alice.remember("orion:ads", "Ads paused", "memo", DAY)
        first = lambda query: self.alice.recall(query, limit=1)["records"][0]["subject"]
        self.assertEqual(first("who runs Project-03 ads"), "b3:ads")
        self.assertEqual(first("Orion ads status"), "orion:ads")
        self.assertEqual(first("who runs the ads"), "b2:ads")

    def test_stored_private_and_provenance(self):
        before = datetime.now(timezone.utc).date().isoformat()
        result = self.alice.remember(" Orion:Ads ", "North", "brief")
        self.assertEqual(result["outcome"], "stored")
        record = result["record"]
        self.assertIn(record["observed"], [before, datetime.now(timezone.utc).date().isoformat()])
        self.assertEqual(record, {
            "id": "m1", "subject": KEY, "author": "a", "source": "brief", "fact": "North",
            "observed": record["observed"], "status": "private", "approved_by": None,
            "history": [],
        })
        self.assertEqual(self.store.rows["m1"]["metadata"]["ar"], 1)
        self.assertEqual(self.alice.subjects()["subjects"], [KEY])
        self.assertEqual(self.alice.history(KEY)["record"], record)
        self.assertEqual(self.alice.recall("Orion")["records"], [brief(record)])
        self.assertEqual(self.bob.subjects()["subjects"], [])
        self.assertIsNone(self.bob.history(KEY)["record"])
        self.assertEqual(self.bob.recall("Orion"), {"records": [], "conflicts": []})

    def test_already_known_normalizes_unicode_case_and_spaces_without_writing(self):
        first = self.alice.remember(KEY, "Straße  Agency", "brief", DAY)["record"]
        self.store.calls.clear()
        hit = self.alice.remember(KEY, " STRASSE\nagency ", "second", "2024-01-01")
        self.assertEqual(hit["outcome"], "already_known")
        self.assertEqual(hit["record"], first)
        self.assertEqual(self.store.calls, [("list",)])
        self.review.approve(first["id"])
        self.store.calls.clear()
        self.assertEqual(self.bob.remember(KEY, "Straße Agency", "x")["outcome"], "already_known")
        self.assertEqual(self.store.calls, [("list",)])

    def test_equal_day_supersedes_and_old_record_is_archived(self):
        self.draft()
        self.store.calls.clear()
        result = self.alice.remember(KEY, "In-house", "memo", DAY)
        self.assertEqual(result["outcome"], "superseded")
        self.assertEqual(self.store.calls, [("list",), ("add", "a"), ("delete", "m1", "a")])
        self.assertEqual(list(self.store.rows), ["m2"])
        old, = result["record"]["history"]
        self.assertIsNotNone(datetime.fromisoformat(old.pop("replaced_at")).tzinfo)
        self.assertEqual(old, {"fact": "North", "source": "brief", "observed": DAY,
                               "author": "a", "approved_by": None})

    def test_stale_rejected_for_own_and_other_author(self):
        shared = self.shared()
        self.store.calls.clear()
        for agent in (self.alice, self.bob):
            result = agent.remember(KEY, "old", "archive", "2025-01-01")
            self.assertEqual(result["outcome"], "stale_rejected")
            self.assertEqual(result["record"], shared)
        self.assertEqual(self.store.calls, [("list",), ("list",)])

    def test_shared_predecessor_survives_until_approval_and_is_not_duplicated(self):
        shared = self.shared()
        new = self.alice.remember(KEY, "In-house", "contract", "2026-03-10")["record"]
        self.assertEqual(new["status"], "private")
        self.assertIsNone(new["approved_by"])
        self.assertEqual(self.bob.recall("Orion")["records"], [brief(shared)])
        self.assertEqual(self.alice.recall("Orion")["records"], [brief(new)])
        self.assertEqual(self.bob.history(KEY)["record"], shared)
        accepted = self.review.approve(new["id"], "Reviewer")["record"]
        self.assertEqual(self.bob.recall("Orion")["records"], [brief(accepted)])
        self.assertEqual(accepted["approved_by"], "Reviewer")
        self.assertEqual(accepted["history"], new["history"])
        self.assertEqual(accepted["history"][0]["approved_by"], "Sam")
        self.assertEqual(self.bob.subjects()["provenance"][KEY]["replaced"]["fact"], "North")
        self.assertEqual(len(self.store.rows), 1)
        self.assertEqual(self.review.pending(), [])

    def test_approval_does_not_publish_draft_history(self):
        self.draft()
        final = self.alice.remember(KEY, "Changed", "public", DAY)["record"]
        self.review.approve(final["id"])
        self.assertEqual(self.alice.history(KEY)["record"]["history"][0]["fact"], "North")
        for result in (self.bob.subjects(), self.bob.recall("ads"), self.bob.history(KEY),
                       self.bob.remember(KEY, "Changed", "other", DAY)):
            self.assertNotIn("North", json.dumps(result))
            self.assertNotIn("brief", json.dumps(result))

    def test_history_retains_last_ten_in_order(self):
        for i in range(14):
            self.alice.remember(KEY, str(i), "revision", DAY)
        history = self.alice.history(KEY)["record"]["history"]
        self.assertEqual([x["fact"] for x in history], list(map(str, range(3, 13))))
        self.assertEqual(len(self.store.rows["m14"]["metadata"]["ar_history"]), 10)

    def test_open_conflict_restricted_to_author_and_review(self):
        shared = self.shared()
        result = self.bob.remember(KEY, "challenger", "internal notes", DAY)
        self.assertEqual(result["outcome"], "conflict")
        self.assertEqual(result["record"]["status"], "conflict")
        self.assertEqual(self.review.pending()[0]["fact"], "challenger")
        self.assertEqual(self.review.pending()[0]["replaces"], [shared])
        self.assertEqual(self.bob.recall("Orion")["records"], [brief(shared)])
        self.assertEqual(self.bob.history(KEY)["conflicts"][0]["record"], result["record"])
        for agent in (self.alice, self.eve):
            for view in (agent.subjects(), agent.recall("Orion"), agent.history(KEY)):
                self.assertEqual(view["conflicts"], [{"subject": KEY, "authors": ["a", "b"],
                                                       "author": "b"}])
                self.assertNotIn("challenger", json.dumps(view))
                self.assertNotIn("internal notes", json.dumps(view))
            self.assertEqual(agent.history(KEY)["record"], shared)

    def test_second_dispute_revision_does_not_activate_or_duplicate_it(self):
        self.shared()
        first = self.bob.remember(KEY, "South", "notes", DAY)
        self.assertEqual(self.bob.remember(KEY, "south", "x", DAY)["outcome"], "already_known")
        second = self.bob.remember(KEY, "East", "update", DAY)
        self.assertEqual(second["outcome"], "conflict")
        self.assertNotIn(first["record"]["id"], self.store.rows)
        self.assertEqual(self.bob.history(KEY)["record"]["fact"], "North")
        self.assertEqual(len(self.review.pending()), 1)
        self.review.approve(second["record"]["id"])
        self.assertNotIn("South", json.dumps(self.alice.history(KEY)))

    def test_approve_conflict_replaces_shared_other_disputes_stay_open(self):
        shared = self.shared()
        challenge = self.bob.remember(KEY, "East", "notes", DAY)["record"]
        other = self.eve.remember(KEY, "West", "notes", DAY)["record"]
        self.store.calls.clear()
        chosen = self.review.approve(challenge["id"], "Pat")["record"]
        self.assertEqual(self.store.calls, [("list",), ("add", "b"), ("delete", shared["id"], "a"),
                                            ("delete", challenge["id"], "b")])
        self.assertEqual(chosen["author"], "b")
        self.assertEqual(chosen["history"][0]["fact"], "North")
        self.assertEqual(self.alice.history(KEY)["record"], chosen)
        self.assertEqual([r["id"] for r in self.review.pending()], [other["id"]])
        self.assertEqual(self.alice.recall("ads")["conflicts"][0]["authors"], ["b", "e"])

    def test_conflict_on_unapproved_original_never_exposes_it(self):
        self.draft()
        challenge = self.bob.remember(KEY, "East", "secret source", DAY)
        self.assertEqual(challenge["outcome"], "conflict")
        self.assertNotIn("North", json.dumps(challenge))
        self.assertIsNone(self.bob.history(KEY)["record"])
        self.assertEqual(self.eve.recall("ads")["records"], [])
        self.assertEqual(self.eve.subjects()["subjects"], [KEY])
        self.assertEqual(self.eve.recall("ads")["conflicts"][0]["authors"], ["a", "b"])
        self.review.approve(challenge["record"]["id"])
        self.assertEqual(self.alice.history(KEY)["record"]["fact"], "East")
        self.assertEqual(self.alice.history(KEY)["record"]["history"][0]["fact"], "North")
        self.assertEqual(self.eve.history(KEY)["record"]["history"], [])

    def test_conflict_approval_folds_shared_and_draft_without_a_duplicate(self):
        self.shared()
        self.alice.remember(KEY, "Provisional", "draft", DAY)
        challenger = self.bob.remember(KEY, "South", "notes", DAY)["record"]
        approved = self.review.approve(challenger["id"])["record"]
        self.assertEqual([h["fact"] for h in approved["history"]], ["North", "Provisional"])
        self.assertEqual(len(self.store.rows), 1)
        for agent in (self.bob, self.eve):
            visible = agent.history(KEY)["record"]
            self.assertEqual([h["fact"] for h in visible["history"]], ["North"])
            self.assertNotIn("Provisional", json.dumps(visible))

    def test_reject_restores_baseline_and_cannot_target_shared_or_foreign(self):
        shared = self.shared()
        draft = self.alice.remember(KEY, "Edit", "x", DAY)["record"]
        dispute = self.bob.remember(KEY, "East", "x", DAY)["record"]
        for r in (draft, dispute):
            self.assertEqual(self.review.reject(r["id"])["outcome"], "rejected")
        self.assertEqual(self.alice.history(KEY)["record"], shared)
        self.assertEqual(self.alice.history(KEY)["conflicts"], [])
        self.store.rows["other"] = {"id": "other", "memory": "unmanaged", "metadata": {}}
        for memory_id in (shared["id"], "other", "missing"):
            with self.assertRaises(RecallError):
                self.review.reject(memory_id)
            with self.assertRaises(RecallError):
                self.review.approve(memory_id)
        self.assertEqual(len(self.store.rows), 2)

    def test_stale_search_hit_resolves_by_subject_with_order_filtering_and_limit(self):
        self.draft()
        stale = self.store.rows["m1"]
        stale["metadata"] = json.dumps(stale["metadata"])
        current = self.alice.remember(KEY, "In-house", "memo", DAY)["record"]
        second = self.alice.remember("orion:budget", "15", "ledger", DAY)["record"]
        hidden = self.bob.remember("orion:cfo", "Pat", "notes", DAY)["record"]
        foreign = {"id": "f", "memory": "old", "metadata": {"ar_subject": KEY}}
        self.store.rows["f"] = foreign
        self.store.hits = [foreign, self.store.rows[hidden["id"]], stale, stale,
                           self.store.rows[second["id"]]]
        self.store.calls.clear()
        self.assertEqual(self.alice.recall("Orion", 1)["records"], [brief(current)])
        self.assertEqual([call[0] for call in self.store.calls], ["search", "list"])
        self.assertEqual(self.alice.recall("Orion")["records"], [brief(current), brief(second)])
        self.store.hits = [foreign]
        self.assertEqual(self.alice.recall("Orion")["records"], [])

    def test_invalid_inputs_fail_before_store_access(self):
        for key in (" ", "a", ":ads", "a:b:c", "a:b c"):
            with self.assertRaises(RecallError):
                self.alice.remember(key, "x", "y")
        for day in ("2026-02-29", "20260301", "2026-3-1", 3):
            with self.assertRaises(RecallError):
                self.alice.remember(KEY, "x", "y", day)
        for limit in (False, 0, -1, 2.5):
            with self.assertRaises(RecallError):
                self.alice.recall("Orion", limit)
        with self.assertRaises(RecallError):
            self.alice.remember(KEY, "  ", "x")
        with self.assertRaises(RecallError):
            self.alice.remember(KEY, "x", "  ")
        self.assertFalse(self.store.calls)

    def test_add_and_listing_failures_never_delete_old(self):
        draft = self.draft()
        self.store.calls.clear()
        for self.store.failure in ("list", "add"):
            with self.assertRaises(RecallError):
                self.alice.remember(KEY, "new", "memo", DAY)
            with self.assertRaises(RecallError):
                self.review.approve(draft["id"])
        self.assertEqual(list(self.store.rows), [draft["id"]])
        self.assertNotIn("delete", [call[0] for call in self.store.calls])

    def test_cleanup_failure_reported_and_duplicate_lane_not_silently_selected(self):
        self.draft()
        self.store.failure = "delete"
        with self.assertRaisesRegex(RecallError, "cleanup failed"):
            self.alice.remember(KEY, "new", "memo", DAY)
        self.assertEqual(len(self.store.rows), 2)
        with self.assertRaisesRegex(RecallError, "Duplicate"):
            self.alice.history(KEY)
