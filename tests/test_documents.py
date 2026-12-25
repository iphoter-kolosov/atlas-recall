import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from atlas_recall.cli import documents_enabled
from atlas_recall.core import AtlasRecall, RecallError, Review
from atlas_recall.meko import MekoError, MekoStore
from tests.fakes import FakeStore

PASSAGE = {"document_id": "d1", "passage": "From December the team runs ads in-house.", "score": 0.99}


class ReviewDocumentsTest(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.store.passages = [PASSAGE]
        AtlasRecall(self.store, "codex").remember("orion:ads", "Orion runs ads in-house", "chat", "2026-12-01")

    def test_reviewer_sees_team_documents_only_when_switched_on(self):
        self.assertNotIn("documents", Review(self.store).pending()[0])
        self.assertEqual(Review(self.store, documents=True).pending()[0]["documents"], [PASSAGE])

    def test_search_failure_is_shown_and_does_not_hide_the_fact(self):
        self.store.failure = "documents"
        record, = Review(self.store, documents=True).pending()
        self.assertEqual(record["documents_error"], "Knowledge base search failed")
        self.assertEqual(record["subject"], "orion:ads")

    def test_switch_needs_a_datapack(self):
        with patch.dict("os.environ", {"ATLAS_RECALL_DOCS": "1", "MEKO_DATAPACK_ID": ""}):
            with self.assertRaises(RecallError):
                documents_enabled()


class MekoDocumentsTest(unittest.TestCase):
    def setUp(self):
        opener = self.enterContext(patch("atlas_recall.meko.build_opener"))
        self.send = opener.return_value.open
        self.store = MekoStore("secret-key", "a", datapack="pack")

    def test_promoted_facts_are_not_reported_as_documents(self):
        hits = {"results": [
            {"document_id": "copy", "chunk_text": "a promoted fact", "metadata_filters": {"memory_id": "m1"}},
            {"document_id": "d1", "chunk_text": "a team file", "metadata_filters": {}, "rerank_score": 0.51234},
            {"document_id": "d2", "chunk_text": "an unrelated file", "metadata_filters": {}, "rerank_score": 0.0},
        ]}
        with patch.object(self.store, "_call", return_value=hits):
            self.assertEqual(self.store.documents("q", 2),
                             [{"document_id": "d1", "passage": "a team file", "score": 0.512}])

    def test_upload_form_never_receives_the_meko_key(self):
        ticket = {"url": "https://storage.invalid", "fields": {"policy": "p"}, "key": "k", "already_uploaded": False}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "note.md"
            path.write_text("synthetic", encoding="utf-8")
            with patch.object(self.store, "call", side_effect=[ticket, {"state": "completed"}]):
                self.assertEqual(self.store.add_document(path), {"document": "note.md", "state": "completed"})
        request = self.send.call_args.args[0]
        self.assertNotIn("secret-key", json.dumps(dict(request.header_items())))
        self.assertNotIn(b"secret-key", request.data)
        self.assertIn(b"synthetic", request.data)

    def test_unsupported_file_and_missing_datapack_are_refused(self):
        with self.assertRaises(MekoError):
            self.store.add_document(Path("secrets.env"))
        with self.assertRaises(MekoError):
            MekoStore("k", "a").documents("q", 1)


if __name__ == "__main__":
    unittest.main()
