import io
import json
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from atlas_recall import cli, server
from tests.fakes import brief
from atlas_recall.core import AtlasRecall
from atlas_recall.meko import MekoError
from demo import seed
from tests.fakes import FakeStore

ARGS = {"subject": "orion:ads", "fact": "North", "source": "memo", "observed": "2026-03-08"}


def request(method, params=None, request_id=1):
    message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if request_id is not None:
        message["id"] = request_id
    return json.dumps(message) + "\n"


def call(name, arguments=None, request_id=1):
    return request("tools/call", {"name": name, "arguments": arguments or {}}, request_id)


class InterfaceTest(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.api = AtlasRecall(self.store, "codex:unit")

    def exchange(self, messages):
        output = io.StringIO()
        server.serve(self.api, io.StringIO(messages), output)
        return [json.loads(line) for line in output.getvalue().splitlines()]

    def review(self, *args, expected=0):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (patch.object(cli, "load_api_key", return_value="offline"),
              patch.object(cli, "MekoStore", return_value=self.store),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            code = cli.main(list(args))
        self.assertEqual(code, expected)
        if code:
            self.assertEqual(stdout.getvalue(), "")
            return stderr.getvalue()
        self.assertEqual(stderr.getvalue(), "")
        return json.loads(stdout.getvalue())

    def test_real_stdio_process_handshake_and_discovery_without_network(self):
        init = request("initialize", {"protocolVersion": "2025-06-18"})
        initialized = request("notifications/initialized", request_id=None)
        result = subprocess.run(
            [sys.executable, "-m", "atlas_recall.server"],
            input=init + initialized + request("tools/list", request_id=2) + request("ping", request_id=3),
            text=True, capture_output=True, timeout=5, check=True,
            env={"ATLAS_RECALL_AGENT": "codex:unit", "MEKO_API_KEY": "offline"},
        )
        self.assertEqual(result.stderr, "")
        hello, tools, pong = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(hello["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(hello["result"]["capabilities"], {"tools": {}})
        self.assertEqual(pong["result"], {})
        self.assertEqual(tools["id"], 2)
        self.assertEqual({t["name"] for t in tools["result"]["tools"]},
                         {"remember", "recall", "history", "subjects"})
        for tool in tools["result"]["tools"]:
            schema = tool["inputSchema"]
            self.assertIs(schema["additionalProperties"], False)
            self.assertNotIn("agent", schema["properties"])

    def test_stdio_write_human_approval_then_other_agent_recall_and_rejection(self):
        answer, = self.exchange(call("remember", ARGS))
        self.assertFalse(answer["result"]["isError"])
        stored = json.loads(answer["result"]["content"][0]["text"])
        self.assertEqual(stored, answer["result"]["structuredContent"])
        self.assertEqual(stored["outcome"], "stored")
        pending, = self.review("pending")
        self.assertEqual(pending["author"], "codex:unit")
        self.assertEqual(pending["id"], stored["record"]["id"])
        accepted = self.review("approve", pending["id"], "--by", "Sam")["record"]
        self.assertEqual(accepted["approved_by"], "Sam")
        self.api = AtlasRecall(self.store, "other")
        recall, history, subjects = self.exchange(
            call("recall", {"query": "Orion"}) + call("history", {"subject": "orion:ads"}, 2)
            + call("subjects", request_id=3))
        self.assertEqual(recall["result"]["structuredContent"]["records"], [brief(accepted)])
        self.assertEqual(history["result"]["structuredContent"]["record"], accepted)
        self.assertEqual(subjects["result"]["structuredContent"]["subjects"], ["orion:ads"])
        self.exchange(call("remember", {**ARGS, "fact": "South"}))
        dispute, = self.review("pending")
        self.assertEqual(dispute["fact"], "South")
        self.assertEqual(self.review("reject", dispute["id"])["outcome"], "rejected")
        self.assertEqual(self.review("pending"), [])
        self.assertIn("No pending", self.review("reject", accepted["id"], expected=1))

    def test_identity_cannot_be_spoofed_and_review_is_not_routable(self):
        messages = [
            call("remember", {**ARGS, field: "another"})
            for field in ("agent", "author", "agent_id", "ar_author", "approved_by")
        ] + [call("pending"), call("approve", {"id": "m1"}), call("reject"),
             call("remember", {}), call("remember", {**ARGS, "observed": None}),
             call("history", {"subject": 1}), call("recall", {"query": "x", "limit": True})]
        responses = self.exchange("".join(messages) + call("remember", ARGS, None))
        self.assertEqual(len(responses), len(messages))
        self.assertTrue(all(r["result"]["isError"] for r in responses))
        self.assertEqual(self.store.calls, [])

    def test_errors_are_tool_errors_and_loop_survives_bad_messages(self):
        with patch.object(self.store, "list_all", side_effect=MekoError("Meko HTTP 503")):
            parse, bad, missing, failure, ping = self.exchange(
                "{bad json\n[]\n" + request("approve") + call("remember", ARGS) + request("ping"))
            self.assertEqual(parse["error"]["code"], -32700)
            self.assertEqual(bad["error"]["code"], -32600)
            self.assertEqual(missing["error"]["code"], -32601)
            self.assertTrue(failure["result"]["isError"])
            self.assertIn("Meko HTTP 503", str(failure))
            self.assertNotIn("North", str(failure))
            self.assertIn("Meko HTTP 503", self.review("pending", expected=1))
            self.assertEqual(ping["result"], {})

    def test_missing_agent_fails_before_credentials_are_loaded(self):
        with (patch.object(server, "os") as environment,
              patch.object(server, "load_api_key") as credentials,
              redirect_stderr(io.StringIO()) as stderr):
            environment.environ = {}
            self.assertEqual(server.main(), 1)
            credentials.assert_not_called()
        self.assertIn("ATLAS_RECALL_AGENT", stderr.getvalue())

    def test_synthetic_seed_uses_two_writers_and_leaves_review_to_human(self):
        with (patch.object(seed, "load_api_key", return_value="offline"),
              patch.object(seed, "MekoStore", return_value=self.store),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(seed.main(), 0)
        lines = output.getvalue().splitlines()
        self.assertEqual([line.split()[0] for line in lines[:3]],
                         ["stored", "superseded", "conflict"])
        pending = self.review("pending")
        self.assertEqual({r["status"] for r in pending}, {"private", "conflict"})
        self.assertEqual({r["author"] for r in pending}, {"demo:finch", "demo:wren"})
        self.assertEqual({r["subject"] for r in pending}, {"atlas-demo:moon-orchard-ads"})
        for record in pending:
            self.assertNotIn(record["fact"], output.getvalue())
