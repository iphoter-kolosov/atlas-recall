import unittest
from unittest import mock

from atlas_recall import meko

ERROR = {"content": [{"type": "text", "text": '{"error": "INTERNAL_ERROR"}'}]}
CREATED = {"content": [{"type": "text", "text": '{"id": "conv-1"}'}]}


class ConnectRetry(unittest.TestCase):
    def connect(self, replies):
        store = meko.MekoStore("key", "test:agent")
        replies = iter(replies)

        def post(method, params, notification=False):
            if method == "initialize":
                return {"protocolVersion": meko.PROTOCOL}
            return {} if notification else next(replies)

        with mock.patch.object(store, "_post", post), mock.patch.object(meko.time, "sleep"):
            store._connect()
        return store

    def test_a_failed_conversation_is_opened_again(self):
        self.assertEqual(self.connect([ERROR, CREATED])._conversation, "conv-1")

    def test_a_lasting_failure_is_reported(self):
        with self.assertRaises(meko.MekoError):
            self.connect([ERROR] * 10)



class LostReadRetry(unittest.TestCase):
    def run_tool(self, tool):
        store = meko.MekoStore("key", "test:agent")
        store._conversation = "conv-1"
        replies = iter([meko.MekoError("Meko failed: timeout", lost=True), {"content": [{"type": "text", "text": "{}"}]}])

        def post(method, params, notification=False):
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            return reply

        with mock.patch.object(store, "_post", post), mock.patch.object(meko.time, "sleep"), \
                mock.patch.object(meko.logging.Logger, "warning"):
            return store._call(tool)

    def test_a_read_that_timed_out_is_repeated(self):
        self.assertEqual(self.run_tool("memory_get_by_id"), {})

    def test_an_add_that_timed_out_is_not_repeated(self):
        with self.assertRaises(meko.MekoError):
            self.run_tool("memory_add")


if __name__ == "__main__":
    unittest.main()
