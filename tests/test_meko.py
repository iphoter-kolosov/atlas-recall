import io
import json
import threading
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from atlas_recall.core import AtlasRecall, RecallError, Review
from atlas_recall.meko import ENDPOINT, MekoError, MekoStore
from atlas_recall.server import serve

VERSION = "2025-06-18"


def response(body=b"", *, sse=False, session=None):
    stream = io.BytesIO(body)
    stream.headers = Message()
    stream.headers["Content-Type"] = "text/event-stream; charset=utf-8" if sse else "application/json"
    if session:
        stream.headers["Mcp-Session-Id"] = session
    return stream


def rpc(i, result, **kwargs):
    message = json.dumps({"jsonrpc": "2.0", "id": i, "result": result}).encode()
    if kwargs.get("sse"):
        message = (b": keep-alive\r\n\r\nevent: message\r\ndata: "
                   b'{"jsonrpc":"2.0","method":"notifications/progress"}\r\n\r\n'
                   b"data: " + message + b"\n\n")
    return response(message, **kwargs)


def tool(i, data, **kwargs):
    return rpc(i, {"content": [{"type": "text", "text": json.dumps(data)}]}, **kwargs)


def page(ids, number, pages, total):
    rows = [{"id": str(i), "memory": f"example {i}", "metadata": {}} for i in ids]
    return {"memories": rows, "total": total, "total_pages": pages, "page": number, "page_size": 100}


def hydrate(first, rows):
    """One memory_get_by_id reply per listed row: the real listing carries no metadata."""
    return [tool(first + n, row) for n, row in enumerate(rows)]


class MekoTest(unittest.TestCase):
    def setUp(self):
        # Even an unexpected call is intercepted here, before any sockets open.
        opener = self.enterContext(patch("atlas_recall.meko.build_opener"))
        self.send = opener.return_value.open
        self.store = MekoStore("offline", "a", timeout=4, workers=1)  # scripted replies are ordered

    def replies(self, *messages):
        self.send.side_effect = [
            rpc(1, {"protocolVersion": VERSION}, session="s1", sse=True),
            response(),
            tool(2, {"id": "conversation"}),
            *messages,
        ]

    def requests(self):
        return [json.loads(c.args[0].data) for c in self.send.call_args_list]

    def test_handshake_session_auth_sse_default_datapack_and_real_schemas(self):
        meta = {"ar": 1, "ar_author": "writer", "ar_subject": "area:thing"}
        hit = {"id": "m", "memory": "text", "metadata": meta, "score": 0.73}
        self.replies(
            rpc(3, {"structuredContent": {"results": [hit]}}),
            tool(4, {"results": [{"id": "m", "memory": "text", "event": "ADD"}]}, sse=True),
            tool(5, {"message": "Memory deleted successfully!"}),
            tool(6, page([], 1, 0, 0)),
        )
        self.assertEqual(self.store.search("search", 5), [hit])
        self.assertEqual(self.store.add("text", meta), "m")
        self.store.delete("m", "writer")
        self.assertEqual(self.store.list_all(), [])
        requests = self.requests()
        self.assertEqual([r["method"] for r in requests],
                         ["initialize", "notifications/initialized"] + ["tools/call"] * 5)
        self.assertNotIn("id", requests[1])
        for n, call in enumerate(self.send.call_args_list):
            req = call.args[0]
            self.assertEqual(call.kwargs["timeout"], 4)
            self.assertEqual(req.full_url, ENDPOINT)
            headers = {k.lower(): v for k, v in req.header_items()}
            self.assertEqual(headers["authorization"], "Bearer offline")
            self.assertEqual(headers["x-api-key"], "offline")
            self.assertIn("text/event-stream", headers["accept"])
            if n:
                self.assertEqual(headers["mcp-session-id"], "s1")
                self.assertEqual(headers["mcp-protocol-version"], VERSION)
        calls = [r["params"] for r in requests[2:]]
        self.assertEqual([c["name"] for c in calls], [
            "conversation_create", "memory_search", "memory_add", "memory_delete_by_id",
            "memory_get_all",
        ])
        schemas = json.loads((Path(__file__).resolve().parents[1] / "meko-tools.json").read_text())
        inputs = {schema["name"]: schema["inputSchema"] for schema in schemas}
        for call in calls:
            schema = inputs[call["name"]]
            args = call["arguments"]
            self.assertTrue(args.keys() <= schema["properties"].keys())
            self.assertTrue(set(schema.get("required", [])) <= args.keys())
            self.assertNotIn("datapack_id", args)
            if call["name"] != "conversation_create":
                self.assertEqual(args["conversation_id"], "conversation")
        self.assertEqual(calls[0]["arguments"]["agent_id"], "a")
        self.assertEqual(calls[2]["arguments"]["agent_id"], "writer")
        self.assertEqual(json.loads(calls[2]["arguments"]["metadata"]), meta)
        self.assertEqual(calls[3]["arguments"]["agent_id"], "writer")

    def test_paginated_full_listing_finds_last_page_before_remember(self):
        last = page([201], 3, 3, 201)
        last["memories"][0].update(memory="North", metadata={
            "ar": 1, "ar_author": "a", "ar_subject": "orion:ads", "ar_source": "memo",
            "ar_observed": "2026-03-08", "ar_status": "private", "ar_history": [],
        })
        self.replies(tool(3, page(range(1, 101), 1, 3, 201)),
                     tool(4, page(range(101, 201), 2, 3, 201)), tool(5, last),
                     *hydrate(6, page(range(1, 201), 1, 1, 200)["memories"] + last["memories"]))
        result = AtlasRecall(self.store, "a").remember("orion:ads", "NORTH", "other")
        self.assertEqual(result["outcome"], "already_known")
        self.assertEqual(result["record"]["id"], "201")
        args = [r["params"]["arguments"] for r in self.requests()[3:6]]
        self.assertEqual([a["page"] for a in args], [1, 2, 3])
        self.assertTrue(all(a["page_size"] == 100 and a["mine"] is True for a in args))

    def test_stdio_to_meko_replacement_and_approval_preserve_the_writer_and_history(self):
        private = {"ar": 1, "ar_subject": "orion:ads", "ar_author": "a",
                   "ar_observed": "2026-03-08", "ar_source": "memo", "ar_status": "private",
                   "ar_approved_by": None, "ar_history": []}
        old = {"id": "old", "memory": "North", "metadata": private}
        self.replies(
            tool(3, {"results": [{"id": "old"}], "total": 1, "total_pages": 1}),
            tool(4, old),
            tool(5, {"results": [{"id": "draft", "event": "ADD", "memory": "In-house"}]}),
            tool(6, {"deleted": True}),
        )
        output = io.StringIO()
        request = {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                   "params": {"name": "remember", "arguments": {
                       "subject": "orion:ads", "fact": "In-house", "source": "new brief",
                       "observed": "2026-03-09"}}}
        serve(AtlasRecall(self.store, "a"), io.StringIO(json.dumps(request) + "\n"), output)
        result = json.loads(output.getvalue())["result"]["structuredContent"]
        self.assertEqual(result["outcome"], "superseded")
        calls = [r["params"] for r in self.requests()[3:]]
        self.assertEqual([r["name"] for r in calls],
                         ["memory_get_all", "memory_get_by_id", "memory_add", "memory_delete_by_id"])
        self.assertEqual(calls[-1]["arguments"]["memory_id"], "old")
        draft = calls[2]["arguments"]
        metadata = json.loads(draft["metadata"])
        self.assertEqual(metadata["ar_history"][0]["fact"], "North")
        self.assertEqual(metadata["ar_history"], result["record"]["history"])

        reviewer = MekoStore("offline", "atlas_recall:review")
        self.send.reset_mock()
        self.replies(
            tool(3, {"memories": [{"id": "draft"}], "total_pages": 1, "total": 1}),
            tool(4, {"id": "draft", "memory": draft["text"], "metadata": metadata}),
            tool(5, {"results": [{"id": "public", "event": "ADD", "memory": "In-house"}]}),
            tool(6, {"deleted": True}),
        )
        approved = Review(reviewer).approve("draft", "Pat")
        self.assertEqual(approved["record"]["id"], "public")
        add, delete = [r["params"]["arguments"] for r in self.requests()[-2:]]
        self.assertEqual(add["agent_id"], "a")
        self.assertEqual(delete["agent_id"], "a")
        self.assertEqual(delete["memory_id"], "draft")
        self.assertEqual(json.loads(add["metadata"]),
                         {**metadata, "ar_status": "shared", "ar_approved_by": "Pat"})

    def test_short_pages_are_not_end_when_more_pages_are_declared(self):
        self.replies(tool(3, {"results": [{"id": "1"}], "total_pages": 2, "total": 2}),
                     tool(4, {"results": [{"id": "2"}], "total_pages": 2, "total": 2}),
                     *hydrate(5, [{"id": "1"}, {"id": "2"}]))
        self.assertEqual(self.store.list_all(), [{"id": "1"}, {"id": "2"}])

    def test_listing_is_hydrated_once_per_record_and_rejects_a_wrong_record(self):
        listing = {"memories": [{"id": "m", "data": "text"}], "total": 1, "total_pages": 1}
        full = {"id": "m", "memory": "text", "metadata": {"ar": 1}}
        self.replies(tool(3, listing), tool(4, full), tool(5, listing),
                     tool(6, {"memories": [{"id": "n"}], "total": 1, "total_pages": 1}),
                     tool(7, {"id": "other"}))
        self.assertEqual(self.store.list_all(), [full])
        self.assertEqual(self.store.list_all(), [full])
        with self.assertRaisesRegex(MekoError, "different record"):
            self.store.list_all()

    def test_repeated_page_or_incomplete_listing_never_becomes_a_write(self):
        self.replies(tool(3, page([1], 1, 2, 2)), tool(4, page([1], 2, 2, 2)),
                     tool(5, page([1], 1, 1, 2)), tool(6, {"unknown": []}))
        for _ in range(3):
            with self.assertRaises(MekoError):
                AtlasRecall(self.store, "a").remember("area:thing", "x", "source")
        self.assertEqual({r["params"]["name"] for r in self.requests()[3:]}, {"memory_get_all"})

    def test_rpc_errors_tool_errors_and_bad_content_are_redacted(self):
        private_text = "do not log this fact"
        cases = [
            response(json.dumps({"id": 3, "error": {"code": -32603, "message": private_text}}).encode()),
            rpc(4, {"isError": True, "content": [{"type": "text", "text": private_text}]}),
            tool(5, {"error": private_text}),
            rpc(6, {"structuredContent": {"error": {"message": private_text}}}),
            rpc(7, {"content": [{"type": "text", "text": private_text}]}),
            response(b"{"),
            rpc(12345, {"structuredContent": {"results": []}}),
            tool(10, {"results": None}),
        ]
        self.replies(*cases)
        for n in range(len(cases)):
            with self.subTest(case=n), self.assertRaises(MekoError) as raised:
                self.store.search(private_text, 2)
            self.assertIn("memory_search", str(raised.exception))
            self.assertNotIn(private_text, str(raised.exception))
            self.assertNotIn("offline", str(raised.exception))

    def test_http_timeout_and_transport_errors_no_retry(self):
        self.replies(HTTPError(ENDPOINT, 401, "private", {}, io.BytesIO()),
                     TimeoutError("private"), URLError(TimeoutError("private")),
                     URLError("private"), OSError("private"))
        for n, reason in enumerate(("HTTP 401", "timeout", "timeout", "connection", "transport")):
            with self.assertRaisesRegex(MekoError, reason) as raised:
                self.store.list_all()
            self.assertNotIn("private", str(raised.exception))
            self.assertEqual(self.send.call_count, n + 4)

    def test_gateway_error_is_retried_for_reads_only(self):
        def bad_gateway():
            return HTTPError(ENDPOINT, 502, "private", {}, io.BytesIO())

        self.replies(bad_gateway(), tool(4, {"results": []}), bad_gateway())
        with patch("atlas_recall.meko.time.sleep") as sleep, self.assertLogs("atlas_recall.meko"):
            self.assertEqual(self.store.search("q", 1), [])
        sleep.assert_called_once_with(1.0)
        with self.assertRaisesRegex(MekoError, "HTTP 502"):
            self.store.add("x", {"ar_author": "a"})

    def test_failed_conversation_creation_stops_before_memory_call(self):
        self.send.side_effect = [rpc(1, {"protocolVersion": VERSION}), response(),
                                 *(tool(n, {"error": "datapack_id_required"}) for n in (2, 3, 4))]
        with patch("atlas_recall.meko.time.sleep"), self.assertRaisesRegex(MekoError, "conversation_create"):
            self.store.list_all()
        self.assertEqual(self.send.call_count, 5)

    def test_initialization_notification_error_is_not_swallowed(self):
        self.send.side_effect = [rpc(1, {"protocolVersion": VERSION}),
                                 response(b'{"error":"private"}')]
        with self.assertRaisesRegex(MekoError, "notifications/initialized"):
            self.store.list_all()
        self.assertEqual(self.send.call_count, 2)

    def test_later_page_error_prevents_writing_from_partial_inventory(self):
        self.replies(tool(3, page([1], 1, 2, 2)), tool(4, {"error": "failed"}))
        with self.assertRaisesRegex(MekoError, "memory_get_all"):
            AtlasRecall(self.store, "a").remember("area:thing", "x", "source")
        self.assertEqual([r["params"]["name"] for r in self.requests()[3:]],
                         ["memory_get_all", "memory_get_all"])

    def test_delete_checks_acknowledged_id_and_plain_text(self):
        self.replies(tool(3, {"deleted": "wrong-id"}), tool(4, {"deleted": "m"}),
                     rpc(5, {"content": [{"type": "text", "text": "Deleted successfully."}]}))
        with self.assertRaisesRegex(MekoError, "requested id"):
            self.store.delete("m", "a")
        self.store.delete("m", "a")
        self.store.delete("other", "a")

    def test_add_and_delete_require_positive_confirmation(self):
        self.replies(tool(3, {"error": "bad"}), tool(4, {"results": []}),
                     tool(5, {"results": [{"id": "m", "event": "UPDATE", "memory": "x"}]}),
                     tool(6, {"results": [{"id": "m", "event": "ADD", "memory": "changed"}]}),
                     tool(7, {"results": [{"event": "ADD", "memory": "x"}]}),
                     tool(8, {"error": "failed"}), tool(9, {"deleted": False}), tool(10, {}))
        for _ in range(5):
            with self.assertRaises(RecallError):
                self.store.add("x", {"ar_author": "a"})
        for _ in range(3):
            with self.assertRaises(MekoError):
                self.store.delete("m", "a")


class ColdStartTest(unittest.TestCase):
    def test_records_are_read_in_parallel_and_keep_the_listing_order(self):
        opener = self.enterContext(patch("atlas_recall.meko.build_opener"))
        together = threading.Barrier(2, timeout=5)  # breaks if the two reads do not overlap

        def answer(request, timeout):
            message = json.loads(request.data)
            if message["method"] == "initialize":
                return rpc(message["id"], {"protocolVersion": VERSION}, session="s1")
            if "id" not in message:
                return response()
            name, arguments = message["params"]["name"], message["params"]["arguments"]
            if name == "conversation_create":
                return tool(message["id"], {"id": "conversation"})
            if name == "memory_get_all":
                return tool(message["id"], page([1, 2], 1, 1, 2))
            together.wait()
            return tool(message["id"], {"id": arguments["memory_id"], "memory": "m", "metadata": {}})

        opener.return_value.open.side_effect = answer
        rows = MekoStore("offline", "a", workers=2).list_all()
        self.assertEqual([row["id"] for row in rows], ["1", "2"])

