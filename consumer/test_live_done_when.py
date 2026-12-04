import unittest

from consumer.live_done_when import (
    FAIL, LIVE, NONE, PASS, UNVERIFIABLE, VERIFIED_AFTER_MERGE, ItemResult,
    VerificationRecord, classify_issue_body, format_record, parse_record,
)


class ClassifyTest(unittest.TestCase):
    def test_live_items(self):
        c = classify_issue_body("## Done when\n- [ ] unit tests pass\n- [ ] works live in production\n- [x] live thing done\n")
        self.assertEqual(c.kind, LIVE)
        self.assertEqual(c.live_items, ("works live in production",))

    def test_verified_after_merge(self):
        c = classify_issue_body("Body\n\n### Verified after merge\n- release cut\n- deploy ok\n\n### Other\n- x\n")
        self.assertEqual(c.kind, VERIFIED_AFTER_MERGE)
        self.assertEqual(c.post_merge_items, ("release cut", "deploy ok"))

    def test_both_prefers_post_merge_but_keeps_live(self):
        c = classify_issue_body("## Done when\n- runs live\n\n### Verified after merge\n- tag\n")
        self.assertEqual(c.kind, VERIFIED_AFTER_MERGE)
        self.assertTrue(c.has_live_items and c.has_post_merge_list)

    def test_neither(self):
        c = classify_issue_body("## Done when\n- tests pass\n\nSome live text outside a list.")
        self.assertEqual(c.kind, NONE)
        self.assertFalse(c.has_live_items or c.has_post_merge_list)

    def test_malformed(self):
        for bad in (None, "", "   ", 42, "###", "### Verified after merge", "```\n### Verified after merge\n- a\n```", "\x00## Done when\n-"):
            self.assertEqual(classify_issue_body(bad).kind, NONE, repr(bad))

    def test_crlf(self):
        c = classify_issue_body("### Verified after merge\r\n- a\r\n")
        self.assertEqual(c.post_merge_items, ("a",))


class RecordTest(unittest.TestCase):
    def test_round_trip(self):
        rec = VerificationRecord((
            ItemResult("release cut", PASS, "tag v1 exists"),
            ItemResult("deploy ok", FAIL, "health check 500"),
            ItemResult("needs prod creds", UNVERIFIABLE),
        ))
        self.assertEqual(parse_record(format_record(rec)), rec)
        self.assertEqual(rec.overall, FAIL)

    def test_round_trip_empty(self):
        rec = VerificationRecord()
        self.assertEqual(parse_record(format_record(rec)), rec)
        self.assertEqual(rec.overall, UNVERIFIABLE)

    def test_embedded_in_comment(self):
        rec = VerificationRecord((ItemResult("a", PASS, "ok"),))
        self.assertEqual(parse_record("intro\n" + format_record(rec)), rec)
        self.assertEqual(rec.overall, PASS)

    def test_malformed_returns_none(self):
        for bad in (None, "", "no marker", format_record(VerificationRecord()) + "- [maybe] x\n", format_record(VerificationRecord()) + "garbage\n"):
            self.assertIsNone(parse_record(bad), repr(bad))

    def test_bad_status_rejected(self):
        with self.assertRaises(ValueError):
            ItemResult("a", "ok")


if __name__ == "__main__":
    unittest.main()


# An item's Done-when: the verifier was handed the code test (its "live active units"
# adjective) and never the dev click-through, so the closer could not confirm the epic.
DONE_WHEN_CODE_AND_LIVE = """## Done when
- A new real-Postgres test in this repo, `test_rollups_units_active_pg.py::test_units_active_counts_only_live_active_units`, seeds one brand with 2 `active` units, 1 `pending` unit, 1 `suspended` unit and 1 `active` unit with `deleted_at` set. It asserts `units_active == 2` for that brand and `units_active == 0` for a second brand with no units. It fails on origin/dev, because the key is missing, and passes after the fix.
- In the same file, `test_units_active_is_rls_scoped` checks that a Regional HQ caller gets `units_active` equal to only their region's live active units, not the brand-wide total.
- `test_handler_grant_coverage_pg.py` and `test_rollups_lead_visibility_pg.py` pass unchanged.
- Frontend: `OverviewPanel.test.tsx` has a case with a fixture where `units_active` and `onboarding_complete` differ (e.g. 9 and 0). It asserts that the "Active units" figure shows `units_active`, and it fails against the current `active={r.onboarding_complete}`.
- Dev click-through as HQ Admin on the tenant Overview: the Demo Brand card's "Active units" number matches the count of `status = 'active'` units returned by `GET /api/v1/units?brand_id=00000000-0000-0000-0000-00000000000b`, which is 9 at filing.
"""


class LiveItemSelectionTest(unittest.TestCase):
    def test_picks_the_dev_click_through_not_the_code_test(self):
        from consumer.live_done_when import classify_issue_body

        live = classify_issue_body(DONE_WHEN_CODE_AND_LIVE).live_items
        self.assertEqual(len(live), 1, live)
        self.assertTrue(live[0].startswith("Dev click-through as HQ Admin"))

    def test_code_and_live_items_are_not_live_only(self):
        from consumer.live_done_when import is_live_only, is_live_only_body

        self.assertFalse(is_live_only(DONE_WHEN_CODE_AND_LIVE))
        self.assertFalse(is_live_only_body(DONE_WHEN_CODE_AND_LIVE))

    def test_environment_words_make_an_item_live(self):
        from consumer.live_done_when import is_live_item

        for text in ("It runs green against dev after PR 252 is deployed",
                     "Dev click-through as HQ Admin on the tenant Overview",
                     "https://dev.example.com/app loads the Overview",
                     "The Leads list on dev shows the region",
                     "A live E2E run passes",
                     "`brainstorm-history.spec.ts` runs green against dev"):
            with self.subTest(text):
                self.assertTrue(is_live_item(text))

    def test_a_code_test_with_the_adjective_live_is_not_live(self):
        from consumer.live_done_when import is_live_item

        for text in ("`test_units_active_is_rls_scoped` counts only live active units",
                     "A unit test asserts live units are counted",
                     "A new real-Postgres test in this repo covers live rows",
                     "A unit test builds the dossier from a full-size real candidate captured on dev"):
            with self.subTest(text):
                self.assertFalse(is_live_item(text))


# An item's body as filed (the plugin-plan template's plain-line Done-when form).
BODY_PLAN_FORM = "Part of #178\n\nAdd the draft panel, finalise and download to the PRD view.\n\n- In the PRD view, add a draft panel that renders every section of the stored PRD, with an **Update draft** button.\n- While `drafting`, poll the PRD (as the run view polls candidates) until it is `draft` or `failed`.\n- `failed` shows the reason, the previous draft if there is one, and a retry.\n- **Mark final** calls finalise.\n- **Download markdown** fetches `/api/v1/plugins/idea-scout/candidates/{id}/prd.md` with the founder's auth. If the plugin host requires a bearer token, it fetches the file as a blob and saves it.\n- All new CSS classes are defined, as in the previous milestone.\n\nDone when (pre-merge):\n- vitest covers each status (`interviewing` with no draft, `drafting` polling, `draft`, `final`, `failed` with and without a previous draft), Update draft, Mark final, and the download triggering a request to the `.md` route.\n\nVerified after merge (fleet-owned): on dev, end to end as a founder. Scout, Build a PRD, 5+ turns, Update draft, Mark final, Download. The downloaded `.md` is accepted by `/biffo-sibling-plan` as a local PRD, which reads its Functional Requirements, User Stories, API Expectations, UX Surfaces, Permissions and Data Model Alignment sections.\n\n\n\nVERDICT: PLAN\n\n(via biffo-fleet-v2's planner)"


class PlainLineDoneWhenTest(unittest.TestCase):
    """"Done when (pre-merge):" / "Verified after merge (fleet-owned): ..." written as plain lines parse as sections.
    If neither parses, the verifier is never dispatched and the closer's UNVERIFIED goes to needs-human."""

    def test_after_merge_line_is_a_post_merge_item(self):
        c = classify_issue_body(BODY_PLAN_FORM)
        self.assertEqual(c.kind, VERIFIED_AFTER_MERGE)
        self.assertEqual(len(c.post_merge_items), 1, c.post_merge_items)
        self.assertTrue(c.post_merge_items[0].startswith("on dev, end to end as a founder"))

    def test_pre_merge_vitest_item_is_code_not_live(self):
        from consumer.live_done_when import has_done_when_section, is_live_only

        self.assertEqual(classify_issue_body(BODY_PLAN_FORM).live_items, ())
        self.assertTrue(has_done_when_section(BODY_PLAN_FORM))
        self.assertFalse(is_live_only(BODY_PLAN_FORM))  # the vitest item is code work

    def test_plain_done_when_with_bullets_and_bold(self):
        body = "Intro.\n\n**Done when:**\n- [ ] it works on dev as HQ Admin\n- [ ] unit tests pass\n"
        c = classify_issue_body(body)
        self.assertEqual(c.live_items, ("it works on dev as HQ Admin",))

    def test_parenthetical_markdown_post_merge_heading(self):
        c = classify_issue_body("### Verified after merge (fleet-owned)\n- the page loads on dev\n")
        self.assertEqual(c.post_merge_items, ("the page loads on dev",))

    def test_a_sentence_starting_done_when_is_not_a_heading(self):
        body = "Done when this merges, the parser: is fine.\n- [ ] it works on dev\n"
        self.assertEqual(classify_issue_body(body).kind, NONE)

    def test_a_label_in_a_code_fence_is_not_a_heading(self):
        body = "```\nDone when:\n- it works on dev\n```\n"
        self.assertEqual(classify_issue_body(body).kind, NONE)

    def test_live_lines_fallback_takes_the_bodys_own_live_asks(self):
        from consumer.live_done_when import live_lines

        lines = live_lines("Summary.\n\nCheck it on dev as a founder, end to end.\n- unit tests pass\n")
        self.assertEqual(lines, ("Check it on dev as a founder, end to end.",))
        self.assertEqual(live_lines(None), ())


class UrlAndPersonaAreNotLiveTest(unittest.TestCase):
    def test_items_naming_a_url_or_a_persona_are_live_only_when_run_against_it(self):
        from consumer.live_done_when import is_live_item, is_live_only

        code = (
            "The example does not name any specific customer or instance (for instance `https://example.com/landing`)",
            "A test shows the persona list includes `platform-admin` with platform-admin rights, and that it is only "
            "provisioned for dev.",
        )
        for text in code:
            with self.subTest(text):
                self.assertFalse(is_live_item(text))
        self.assertTrue(is_live_item("On dev, signing in as `platform-admin` through `bin/live-signin.sh` returns "
                                     "`is_platform_admin: true`."))
        self.assertFalse(is_live_only("## Done when\n- " + code[0] + "\n"))


class RequeuedWithGapsDispatchTest(unittest.TestCase):
    def test_live_only_body_requeued_with_gaps_runs_the_implementer(self):
        from unittest.mock import patch

        from consumer import poll

        body = "## Done when\n- On dev, signing in as admin shows the panel\n"
        with patch("consumer.closure_gaps.fetch_requeued_gaps", return_value=["code gap"]), \
             patch("consumer.liveness.is_liveness_issue", return_value=False), \
             patch("consumer.verify.verify_live_issue") as verify, \
             patch.object(poll, "claim_ready_issue", return_value=True), \
             patch.object(poll, "current_issue_labels", return_value={"ready"}), \
             patch.object(poll, "_loop_tripped", return_value=False), \
             patch.object(poll, "implement_issue", return_value="PR_OPENED") as impl, \
             patch.object(poll, "log"):
            out = poll.dispatch_issue("o/r", 9, "t", body, "main", handoff=False)
        verify.assert_not_called()
        impl.assert_called_once()
        self.assertEqual(out, "PR_OPENED")
