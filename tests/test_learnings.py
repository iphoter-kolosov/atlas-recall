import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch
from urllib.error import HTTPError

from atlas_recall import cli
from atlas_recall.core import AtlasRecall, RecallError, Review
from atlas_recall.meko import MekoError, MekoStore
from tests.fakes import FakeStore
from tests.test_meko import response, rpc, tool

KEY = "orion:ads"
ALWAYS = 99


@patch("atlas_recall.core.time.sleep", lambda _: None)
class LearningsTest(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.one = AtlasRecall(self.store, "a")
        self.two = AtlasRecall(self.store, "b")
        self.review = Review(self.store, learnings=True)

    def draft(self, fact="Run by North", day="2026-03-01", agent=None):
        return (agent or self.one).remember(KEY, fact, "private-note", day)["record"]["id"]

    def approve(self, fact="Run by North", day="2026-03-01"):
        return self.review.approve(self.draft(fact, day), "maria")

    def assert_zone(self, *facts):
        self.assertEqual(len(self.store.zone), len(facts))
        for fact, text in zip(facts, self.store.zone.values()):
            self.assertIn(fact, text)

    def assert_reads_show_one_record(self, fact):
        for agent in (self.one, self.two):
            self.assertEqual([r["fact"] for r in agent.recall("ads")["records"]], [fact])
            self.assertEqual(agent.subjects()["subjects"], [KEY])
            self.assertEqual(agent.history(KEY)["record"]["fact"], fact)
        self.assertEqual(self.review.pending(), [])

    # What is published, and when

    def test_approval_publishes_a_clean_copy_and_the_record_keeps_its_id(self):
        result = self.approve()
        self.assertNotIn("warnings", result)
        (copy_id, text), = self.store.zone.items()
        self.assertEqual(result["record"]["promoted"], copy_id)
        for part in ("Run by North", KEY, "2026-03-01", "maria"):
            self.assertIn(part, text)
        self.assertNotIn("private-note", text)
        self.assertEqual(list(self.store.rows), [result["record"]["id"]])
        self.assert_reads_show_one_record("Run by North")
        # A deployment can make memory_search return promoted rows as well.
        meta = {"ar_copy": 1, "ar_author": "atlas_recall:learnings", "ar_subject": KEY}
        self.store.hits = [{"id": copy_id, "memory": text, "metadata": meta}, *self.store.rows.values()]
        self.assert_reads_show_one_record("Run by North")

    def test_drafts_disputes_and_rejected_texts_are_never_published(self):
        self.draft("Run by East", "2026-02-01")
        self.draft("Run by West", "2026-02-02", self.two)
        self.review.approve(self.draft("Run by North"), "maria")
        for item in self.review.pending():
            self.review.reject(item["id"], "maria")
        self.draft("Run by South", "2026-03-09")
        self.assertEqual(len(self.store.published), 1)
        self.assertIn("Run by North", self.store.published[0])

    def test_nothing_is_published_before_the_approval_is_stored(self):
        promote = self.store.promote

        def checked(memory_id):
            shared = [r["metadata"] for r in self.store.rows.values() if r["metadata"].get("ar_status") == "shared"]
            self.assertEqual([m["ar_promoted"] for m in shared], [memory_id])
            return promote(memory_id)

        self.store.promote = checked
        self.approve()
        self.approve("Run in-house", "2026-03-05")

    def test_new_version_withdraws_the_previous_copy(self):
        self.approve()
        self.approve("Run in-house", "2026-03-05")
        self.assert_zone("Run in-house")
        self.assert_reads_show_one_record("Run in-house")

    def test_accepted_challenge_withdraws_the_copy_of_the_losing_author(self):
        self.approve()
        self.review.approve(self.draft("Run by West", "2026-03-05", self.two), "maria")
        self.assert_zone("Run by West")

    def test_off_by_default_but_an_outdated_copy_is_still_withdrawn(self):
        self.approve()
        self.review = Review(self.store)
        result = self.approve("Run in-house", "2026-03-05")
        self.assertNotIn("promoted", result["record"])
        self.assertEqual(self.store.zone, {})
        self.assertEqual(len(self.store.published), 1)
        with self.assertRaisesRegex(RecallError, "ATLAS_RECALL_LEARNINGS"):
            self.review.share(KEY)

    # One failure per step

    def test_copy_not_added_leaves_the_approval_and_share_publishes_once(self):
        self.store.faults = {"copy": 1}
        result = self.approve()
        self.assertEqual(result["outcome"], "approved")
        self.assertIn("copy failed", result["warnings"][0])
        self.assertEqual(self.store.zone, {})
        self.assertNotIn("warnings", self.review.share(KEY))
        self.assert_zone("Run by North")
        self.assert_reads_show_one_record("Run by North")

    def test_copy_added_despite_an_error_does_not_become_a_second_copy(self):
        self.store.faults, self.store.applied = {"copy": 1}, True
        result = self.approve()
        self.assertEqual((result["outcome"], len(result["warnings"])), ("approved", 1))
        self.assert_reads_show_one_record("Run by North")
        self.assertNotIn("warnings", self.review.share(KEY))
        self.assert_zone("Run by North")
        self.assertEqual((len(self.store.rows), len(self.store.published)), (1, 1))

    def test_failed_save_publishes_nothing_and_leaves_no_copy(self):
        draft = self.draft()
        self.store.faults = {"save": 1}
        with self.assertRaisesRegex(RecallError, "save failed"):
            self.review.approve(draft, "maria")
        self.assertEqual((list(self.store.rows), self.store.published), ([draft], []))
        self.review.approve(draft, "maria")
        self.assert_zone("Run by North")

    def test_save_that_took_effect_despite_an_error_keeps_the_copy_it_refers_to(self):
        draft = self.draft()
        self.store.faults, self.store.applied = {"save": 1}, True
        with self.assertRaises(RecallError):
            self.review.approve(draft, "maria")
        self.assertEqual(self.store.published, [])
        self.assertNotIn("warnings", self.review.share(KEY))
        self.assert_zone("Run by North")
        self.assertEqual(len(self.store.published), 1)

    def test_failed_cleanup_publishes_nothing_and_a_repeat_leaves_one_copy(self):
        draft = self.draft()
        self.store.faults = {"delete": ALWAYS}
        with self.assertRaisesRegex(RecallError, "cleanup failed"):
            self.review.approve(draft, "maria")
        self.assertEqual(self.store.published, [])
        self.store.faults = {}
        result = self.review.approve(draft, "maria")
        self.assertNotIn("warnings", result)
        self.assert_zone("Run by North")
        self.assertEqual(list(self.store.rows), [result["record"]["id"]])

    def test_failed_withdrawal_warns_keeps_the_approval_and_share_finishes_it(self):
        old = self.approve()["record"]["promoted"]
        self.store.faults = {"withdraw": ALWAYS}
        result = self.approve("Run in-house", "2026-03-05")
        self.assertEqual(result["outcome"], "approved")
        self.assertIn(old, result["warnings"][0])
        self.assert_zone("Run by North", "Run in-house")
        self.assert_reads_show_one_record("Run in-house")
        self.store.faults = {}
        self.assertNotIn("warnings", self.review.share(KEY))
        self.assert_zone("Run in-house")
        self.assertEqual(len(self.store.published), 2)

    def test_next_approval_also_finishes_an_earlier_failed_withdrawal(self):
        self.approve()
        self.store.faults = {"withdraw": ALWAYS}
        self.approve("Run in-house", "2026-03-05")
        self.store.faults = {}
        self.approve("Run by South", "2026-03-09")
        self.assert_zone("Run by South")

    def test_withdrawal_that_keeps_failing_is_never_forgotten(self):
        self.approve()
        self.store.faults = {"withdraw": ALWAYS}
        self.approve("Run in-house", "2026-03-05")
        self.assertEqual(len(self.approve("Run by South", "2026-03-09")["warnings"]), 2)
        self.store.faults = {}
        self.review.share(KEY)
        self.assert_zone("Run by South")

    def test_failed_promotion_warns_and_share_publishes_the_same_copy(self):
        self.store.faults = {"promote": ALWAYS}
        result = self.approve()
        self.assertEqual(result["outcome"], "approved")
        self.assertIn("promote failed", result["warnings"][0])
        self.assertEqual(self.store.zone, {})
        self.assert_reads_show_one_record("Run by North")
        self.store.faults = {}
        self.assertNotIn("warnings", self.review.share(KEY))
        self.assertEqual(list(self.store.zone), [result["record"]["promoted"]])

    def test_errors_after_the_step_took_effect_make_no_second_copy_and_no_warning(self):
        self.store.faults, self.store.applied = {"promote": 1}, True
        self.assertNotIn("warnings", self.approve())
        self.store.faults = {"withdraw": 1, "promote": 1}
        self.assertNotIn("warnings", self.approve("Run in-house", "2026-03-05"))
        self.assert_zone("Run in-house")
        self.assertEqual(len(self.store.published), 2)

    def test_failed_save_and_failed_sweep_leave_no_text_behind_after_a_rejection(self):
        draft = self.draft()
        self.store.faults = {"save": 1, "delete": ALWAYS}
        with self.assertLogs("atlas_recall.core", "WARNING"), self.assertRaisesRegex(RecallError, "save failed"):
            self.review.approve(draft, "maria")
        self.assertEqual(len(self.store.rows), 2)
        self.store.faults = {}
        self.review.reject(draft, "maria")
        self.assertEqual((self.store.rows, self.store.published), ({}, []))

    def test_copy_that_was_never_promoted_is_removed_with_its_version(self):
        self.store.faults = {"promote": ALWAYS}
        self.approve()
        self.store.faults = {}
        result = self.approve("Run in-house", "2026-03-05")
        self.assertNotIn("warnings", result)
        self.assert_zone("Run in-house")
        self.assertEqual(list(self.store.rows), [result["record"]["id"]])

    def test_both_late_steps_failing_give_two_warnings_and_one_share_repairs_both(self):
        self.approve()
        self.store.faults = {"withdraw": ALWAYS, "promote": ALWAYS}
        self.assertEqual(len(self.approve("Run in-house", "2026-03-05")["warnings"]), 2)
        self.assert_zone("Run by North")
        self.store.faults = {}
        self.review.share(KEY)
        self.assert_zone("Run in-house")

    def test_interrupted_share_leaves_a_double_that_the_next_share_removes(self):
        Review(self.store).approve(self.draft(), "maria")
        self.store.faults = {"delete": ALWAYS}
        with self.assertRaisesRegex(RecallError, "cleanup failed"):
            self.review.share(KEY)
        self.assertEqual(self.store.published, [])
        self.store.faults = {}
        self.assertNotIn("warnings", self.review.share(KEY))
        self.assert_zone("Run by North")
        self.assert_reads_show_one_record("Run by North")
        self.assertEqual(len(self.store.rows), 1)

    def test_share_never_chooses_between_two_different_approved_versions(self):
        self.approve()
        draft = self.draft("Run in-house", "2026-03-05")
        self.store.faults = {"delete": ALWAYS}
        with self.assertRaisesRegex(RecallError, "cleanup failed"):
            self.review.approve(draft, "maria")
        self.store.faults = {}
        before = dict(self.store.rows)
        with self.assertRaisesRegex(RecallError, "Duplicate"):
            self.review.share(KEY)
        self.assertEqual(self.store.rows, before)
        self.review.approve(draft, "maria")
        self.assert_zone("Run in-house")
        self.assert_reads_show_one_record("Run in-house")

    # Repeats

    def test_share_twice_writes_nothing_new(self):
        self.approve()
        before = (dict(self.store.rows), dict(self.store.zone))
        for _ in range(2):
            self.assertNotIn("warnings", self.review.share(KEY))
        self.assertEqual((self.store.rows, self.store.zone), before)
        self.assertEqual(len(self.store.published), 1)

    def test_share_publishes_a_fact_approved_before_the_switch_and_restores_a_lost_copy(self):
        Review(self.store).approve(self.draft(), "maria")
        self.review.share(KEY)
        self.assert_zone("Run by North")
        self.store.zone.clear()
        self.review.share(KEY)
        self.assert_zone("Run by North")
        self.assert_reads_show_one_record("Run by North")

    def test_copy_that_a_listing_missed_does_not_stay_beside_its_replacement(self):
        self.approve()
        promote, self.store.promote = self.store.promote, lambda memory_id: False
        self.store.add = lambda text, meta, add=self.store.add: (setattr(self.store, "promote", promote), add(text, meta))[1]
        self.review.share(KEY)
        self.assertEqual(len(self.store.published), 2)
        self.assert_zone("Run by North")

    def test_share_refuses_a_subject_without_an_approved_fact(self):
        self.draft()
        with self.assertRaisesRegex(RecallError, "No approved"):
            self.review.share(KEY)
        self.assertEqual(self.store.published, [])


class LearningsCliTest(unittest.TestCase):
    def run_cli(self, store, *args, **env):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, env), patch.object(cli, "load_api_key", return_value="offline"),
              patch.object(cli, "MekoStore", return_value=store), patch("atlas_recall.core.time.sleep"),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            code = cli.main(list(args))
        return code, stdout.getvalue(), stderr.getvalue()

    def test_switch_is_an_environment_variable_and_a_warning_reaches_the_person(self):
        code, _, err = self.run_cli(FakeStore(), "share", KEY, ATLAS_RECALL_LEARNINGS="1", MEKO_DATAPACK_ID="")
        self.assertEqual(code, 1)
        self.assertIn("MEKO_DATAPACK_ID", err)
        for env, copies in (({}, 0), ({"ATLAS_RECALL_LEARNINGS": "1", "MEKO_DATAPACK_ID": "dp"}, 1)):
            store = FakeStore()
            draft = AtlasRecall(store, "a").remember(KEY, "Run by North", "note")["record"]["id"]
            code, out, err = self.run_cli(store, "approve", draft, "--by", "maria", **env)
            self.assertEqual((code, err, len(store.zone)), (0, "", copies))
        store.faults = {"withdraw": ALWAYS}
        draft = AtlasRecall(store, "a").remember(KEY, "Run in-house", "note")["record"]["id"]
        code, out, err = self.run_cli(store, "approve", draft, **env)
        self.assertEqual((code, json.loads(out)["outcome"]), (0, "approved"))
        self.assertIn("Warning: ", err)
        store.faults = {}
        code, out, err = self.run_cli(store, "share", KEY, **env)
        self.assertEqual((code, err, len(store.zone)), (0, "", 1))


class MekoZoneTest(unittest.TestCase):
    def setUp(self):
        opener = self.enterContext(patch("atlas_recall.meko.build_opener"))
        self.send = opener.return_value.open
        self.store = MekoStore("offline", "a", datapack="dp")

    def connected(self, *messages):
        self.send.side_effect = [rpc(1, {"protocolVersion": "2025-06-18"}, session="s1"), response(),
                                 tool(2, {"id": "conversation"}), *messages]

    def zone(self, *ids):
        return {"promoted_memories": [{"id": i} for i in ids], "total": len(ids), "page": 1, "total_pages": 1}

    def test_promote_is_confirmed_by_id_and_a_repeat_finds_the_copy_in_the_zone(self):
        def reply(**ids):
            return {"inserted_ids": [], "updated_ids": [], "not_found_ids": [], **ids}

        self.connected(tool(3, reply(inserted_ids=["m"])),
                       tool(4, reply(not_found_ids=["m"])), tool(5, self.zone("m")),
                       tool(6, reply(not_found_ids=["m"])), tool(7, self.zone("other")),
                       tool(8, reply()))
        self.assertIs(self.store.promote("m"), True)
        self.assertIs(self.store.promote("m"), True)
        self.assertIs(self.store.promote("m"), False)
        with self.assertRaisesRegex(MekoError, "did not confirm"):
            self.store.promote("m")
        calls = [json.loads(c.args[0].data)["params"] for c in self.send.call_args_list[3:]]
        self.assertEqual(calls[0]["name"], "memory_promote")
        self.assertEqual((calls[0]["arguments"]["memory_ids"], calls[0]["arguments"]["datapack_id"]), (["m"], "dp"))
        self.assertIs(calls[2]["arguments"]["promoted"], True)

    def test_withdraw_deletes_one_copy_and_treats_a_missing_one_as_done(self):
        def error(code):
            return HTTPError("https://example.invalid", code, "private", {}, io.BytesIO())

        self.connected(tool(3, self.zone()), error(404), tool(4, self.zone("m/1")), error(500),
                       response(b'{"data": {"deleted": false}}'))
        self.send.side_effect = [response(b'{"data": {"deleted": true}}'), error(404), *self.send.side_effect]
        self.assertIs(self.store.withdraw("m/1"), True)
        self.assertIs(self.store.withdraw("m/1"), False)
        for reason in ("still listed", "HTTP 500", "did not confirm"):
            with self.assertRaisesRegex(MekoError, reason) as raised:
                self.store.withdraw("m/1")
            self.assertNotIn("private", str(raised.exception))
        request = self.send.call_args_list[0].args[0]
        self.assertEqual(request.get_method(), "DELETE")
        self.assertEqual(request.full_url,
                         "https://api.mekodata.ai/api/v1/promoted-memories/m%2F1?datapack_id=dp")
        self.assertEqual(request.get_header("Authorization"), "Bearer offline")

    def test_without_a_named_datapack_nothing_is_published_or_withdrawn(self):
        store = MekoStore("offline", "a")
        for step in (store.promote, store.withdraw):
            with self.assertRaisesRegex(MekoError, "MEKO_DATAPACK_ID"):
                step("m")
        self.send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
