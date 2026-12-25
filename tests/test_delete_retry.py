import unittest
from unittest.mock import patch

from atlas_recall.core import AtlasRecall, RecallError, Review
from tests.fakes import FakeStore


class Flaky(FakeStore):
    """Delete fails `failures` times, optionally after it already took effect."""

    def __init__(self, failures, applied=False):
        super().__init__()
        self.failures, self.applied = failures, applied

    def delete(self, memory_id, author):
        if self.failures:
            self.failures -= 1
            if self.applied:
                super().delete(memory_id, author)
            raise RecallError("delete reported an error")
        super().delete(memory_id, author)


@patch("atlas_recall.core.time.sleep", lambda _: None)
class DeleteRetryTest(unittest.TestCase):
    def approve(self, store):
        record = AtlasRecall(store, "a").remember("area:thing", "fact", "source")["record"]
        Review(store).approve(record["id"])
        return store.list_all()

    def test_one_failure_is_retried_and_leaves_one_row(self):
        self.assertEqual(len(self.approve(Flaky(1))), 1)

    def test_error_after_the_row_is_gone_counts_as_deleted(self):
        self.assertEqual(len(self.approve(Flaky(1, applied=True))), 1)

    def test_persistent_failure_still_reaches_the_human(self):
        with self.assertRaisesRegex(RecallError, "cleanup failed"):
            self.approve(Flaky(9))


if __name__ == "__main__":
    unittest.main()
