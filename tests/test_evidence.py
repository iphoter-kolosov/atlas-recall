import base64
import hashlib
import unittest

from atlas_recall.core import AtlasRecall, RecallError, Review
from atlas_recall.meko import MekoError, MekoStore
from tests.fakes import FakeStore

KEY = "orion:ads"
PASSAGE = "Contract, p. 2: North runs the ads."


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.agent = AtlasRecall(self.store, "a")
        self.review = Review(self.store)

    def remember(self, fact="Run by North", day="2026-03-01", **extra):
        return self.agent.remember(KEY, fact, "contract", day, **extra)

    def test_reviewer_sees_the_passage_and_it_survives_approval_and_replacement(self):
        draft = self.remember(evidence=PASSAGE)["record"]
        self.assertEqual(self.review.pending()[0]["evidence_text"], PASSAGE)
        shared = self.review.approve(draft["id"], "maria")["record"]
        self.assertEqual(shared["evidence"], draft["evidence"])
        newer = self.remember("Run in-house", "2026-03-05")["record"]
        self.assertNotIn("evidence", newer)
        self.review.approve(newer["id"], "maria")
        self.assertEqual(self.agent.history(KEY)["record"]["history"][-1]["evidence"], draft["evidence"])

    def test_missing_original_is_reported_to_the_reviewer(self):
        self.remember(evidence=PASSAGE)
        self.store.originals.clear()
        self.assertEqual(self.review.pending()[0]["evidence_error"], "Original is missing")

    def test_failed_upload_or_oversized_passage_stores_no_fact(self):
        self.store.failure = "evidence"
        for passage in (PASSAGE, "x" * 200_001, " "):
            with self.assertRaises(RecallError):
                self.remember(evidence=passage)
        self.assertEqual(self.store.rows, {})

    def test_altered_bytes_from_meko_are_refused(self):
        store = MekoStore("key", "a")
        store._call = lambda tool, **args: {"content_base64": base64.b64encode(b"other").decode()}
        with self.assertRaises(MekoError):
            store.get_evidence(hashlib.sha256(b"original").hexdigest())
