"""ADR-0020 path 4: DECISION vs CAPABILITY. A capability failure is needs-human and files nothing."""
import os
import tempfile
import unittest
from unittest.mock import patch

from consumer._testing import pr_names_no_issue
from consumer import capability_gap, decision, escalate, liveness, precondition, waiting
from consumer.test_capability_gap import FakeGitHub as GapGitHub
from consumer.test_waiting import FakeGitHub as WaitGitHub
from consumer.transition import Item
from consumer.owner_comments import OwnerInput

FLEET = "example-owner/biffo-fleet"


class GapFlowTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        p = patch.dict(os.environ, {"FLEET_STATE_DIR": d.name})
        p.start()
        self.addCleanup(p.stop)
        self.gh = GapGitHub()
        self.transitions, self.waits, self.comments = [], [], []
        for q in (
            patch("consumer.capability_gap.subprocess.run", self.gh.run),
            patch("consumer.capability_gap.env_for", return_value={}),
            patch("consumer.escalate.transition", side_effect=lambda i, s: self.transitions.append((i, s)) or True),
            patch("consumer.transition.transition", side_effect=lambda i, s: self.transitions.append((i, s)) or True),
            patch("consumer.waiting.wait_on", side_effect=lambda i, t, r="": self.waits.append((i, t, r)) or True),
            patch("consumer.escalate.post_issue_comment", side_effect=lambda r, n, b: self.comments.append((r, n, b)) or True),
        ):
            q.start()
            self.addCleanup(q.stop)

    def test_identity_ignores_numbers_paths_and_hashes_of_an_exception(self):
        a = escalate.gap_identity(escalate.exception_fault(OSError("push failed in /tmp/x42/work at deadbeef1 after 3 tries\nmore")))
        b = escalate.gap_identity(escalate.exception_fault(OSError("push failed in /var/y/work at cafebabe22 after 9 tries")))
        self.assertEqual(a, b)
        self.assertNotEqual(a, escalate.gap_identity(escalate.exception_fault(OSError("disk is full"))))
        self.assertNotEqual(a, escalate.gap_identity(escalate.exception_fault(ValueError("push failed in work after tries"))))

    def test_identity_is_fault_kind_plus_detail_never_a_verdict(self):
        for fault in (escalate.exception_fault(OSError("boom")), escalate.push_timeout_fault("git push timed out", "o/r"),
                      escalate.missing_file_fault("/etc/creds.json"), escalate.host_resource_fault("/tmp space 97%")):
            ident = escalate.gap_identity(fault)
            self.assertTrue(ident.startswith(fault.kind + ": "), ident)
            for token in ("RETRIES_EXHAUSTED", "COULD_NOT_COMPLETE", "UNVERIFIED", "NONE", "implementer"):
                self.assertNotIn(token, ident)
        self.assertIn("/etc/creds.json", escalate.gap_identity(escalate.missing_file_fault("/etc/creds.json")))
        import inspect
        self.assertEqual(list(inspect.signature(escalate.gap_identity).parameters), ["fault"])

    def test_each_detected_fault_is_needs_human_with_its_identity_and_files_nothing(self):
        faults = [escalate.exception_fault(OSError("No space left on device: /tmp/w9")),
                  escalate.push_timeout_fault("git push timed out after 900s (pre-push hook hung)", "o/r"),
                  escalate.missing_file_fault("/etc/fleet/creds.json"),
                  escalate.host_resource_fault("/tmp space 97%, inodes 40% (threshold 90%)")]
        with patch("consumer.escalate.fail", return_value=True) as failed:
            for i, fault in enumerate(faults, start=1):
                with self.subTest(kind=fault.kind):
                    self.assertTrue(escalate.fail_on_fault(Item("o/r", i), "implementer", "ERROR", fault))
                    self.assertEqual(failed.call_args.args,
                                     (Item("o/r", i), "implementer", "ERROR", escalate.fault_cause(fault), fault.detail))
                    self.assertEqual(failed.call_args.kwargs, {"identity": escalate.gap_identity(fault), "fault": True})
        self.assertEqual(self.gh.issues, [])
        self.assertEqual(self.waits, [])
        self.assertTrue(all(s != "needs-human" for _, s in self.transitions))

    def test_the_recorded_and_posted_cause_keeps_its_numbers(self):
        cause = "the files list is at the 3000-file cap after 3/3 reads of 10000000 bytes, blocked by o/other#12"
        with patch("consumer.waiting.find_record", return_value=(None, None)), \
                patch("consumer.waiting.update_record") as record, \
                patch("consumer.escalate._decider_proposal", return_value=None), \
                patch("consumer.precondition.take_recommended", return_value=None), \
                patch("consumer.escalate._post", return_value=True) as post, \
                patch("consumer.escalate.log") as logged:
            escalate.fail(Item("o/r", 1), "merge", "DIFF_UNSERVABLE", cause + " at deadbeef1 in /var/x/work")
        entry = record.call_args.kwargs["failure"]
        self.assertEqual(entry["cause"], cause + " at in")
        self.assertIn(f"**merge DIFF_UNSERVABLE: {cause} at in**", post.call_args.args[1])
        self.assertIn("3000-file cap", logged.call_args.args[0])

    def test_a_fault_cause_is_recorded_and_posted_with_its_numbers_and_repo(self):
        cases = ((escalate.exception_fault(RuntimeError("the files list is at the 3000-file cap")),
                  "exception: RuntimeError: the files list is at the 3000-file cap"),
                 (escalate.exception_fault(OSError(28, "No space left on device")),
                  "exception: OSError: [Errno 28] No space left on device"),
                 (escalate.push_timeout_fault("timed out after 900s", "acme/web2"),
                  "push timeout: git push timed out for acme/web2"),
                 (escalate.missing_file_fault("/etc/fleet/creds2.json"), "missing file: /etc/fleet/creds2.json"))
        for fault, cause in cases:
            with self.subTest(cause=cause), \
                    patch("consumer.waiting.find_record", return_value=(None, None)), \
                    patch("consumer.waiting.update_record") as record, \
                    patch("consumer.escalate._decider_proposal", return_value=None), \
                    patch("consumer.precondition.take_recommended", return_value=None), \
                    patch("consumer.escalate._post", return_value=True) as post, \
                    patch("consumer.escalate.log") as logged:
                self.assertTrue(escalate.fail_on_fault(Item("o/r", 1), "implementer", "ERROR", fault))
                entry = record.call_args.kwargs["failure"]
                self.assertEqual(entry["cause"], cause)
                self.assertEqual(entry["identity"], escalate.gap_identity(fault))
                self.assertIn(f"**implementer ERROR: {cause}**", post.call_args.args[1])
                self.assertIn(cause, logged.call_args.args[0])

    def test_a_repeated_fault_with_other_numbers_and_paths_posts_once(self):
        records = {}
        with patch("consumer.waiting.find_record", side_effect=lambda i: (None, dict(records))), \
                patch("consumer.waiting.update_record", side_effect=lambda i, **kw: records.update(kw) or True), \
                patch("consumer.escalate._decider_proposal", return_value=None), \
                patch("consumer.precondition.take_recommended", return_value=None), \
                patch("consumer.escalate._post", return_value=True) as post:
            for text in ("push failed in /srv/x42/work after 9 tries", "push failed in /var/y/work after 10 tries"):
                escalate.fail_on_fault(Item("o/r", 1), "implementer", "ERROR", escalate.exception_fault(OSError(text)))
        self.assertEqual(post.call_count, 1)
        self.assertIn("after 10 tries", records["failure"]["cause"])

    def test_a_different_missing_file_on_one_item_is_posted_and_the_same_one_is_not(self):
        records = {}
        first, second = "/etc/fleet/creds.json", "/srv/other/token.pem"
        with patch("consumer.waiting.find_record", side_effect=lambda i: (None, dict(records))), \
                patch("consumer.waiting.update_record", side_effect=lambda i, **kw: records.update(kw) or True), \
                patch("consumer.escalate._decider_proposal", return_value=None), \
                patch("consumer.precondition.take_recommended", return_value=None), \
                patch("consumer.escalate._post", return_value=True) as post:
            for path, posts in ((first, 1), (first, 1), (second, 2), (second, 2), (first, 3)):
                escalate.fail_on_fault(Item("o/r", 1), "implementer", "FAILED", escalate.missing_file_fault(path))
                self.assertEqual(post.call_count, posts, path)
                self.assertIn(path, post.call_args.args[1])
            del records["failure"]["identity"]  # as rebuilt from the item's comment
            escalate.fail_on_fault(Item("o/r", 1), "implementer", "FAILED", escalate.missing_file_fault(first))
        self.assertEqual(post.call_count, 3)

    def test_a_long_missing_file_path_repeats_against_a_record_without_an_identity(self):
        fault = escalate.missing_file_fault(f"/srv/{'deep/' * 30}creds.json")
        cause = escalate.fault_cause(fault)[:200]
        rebuilt = {"agent": "implementer", "outcome": "FAILED", "cause": cause}
        self.assertEqual(escalate._failure_identity(rebuilt),
                         escalate._failure_identity({**rebuilt, "identity": escalate.gap_identity(fault)}))

    def test_missing_files_differing_in_a_hash_like_part_or_after_the_identity_cut_are_each_posted(self):
        long = "/srv/" + "d/" * 60
        for first, second in (("/srv/deadbeef1/creds", "/srv/cafebabe2/creds"),
                              ("/srv/1234567/creds", "/srv/7654321/creds"),
                              (long + "a.json", long + "b.json"),
                              ("/srv/" + "d/" * 150 + "a.json", "/srv/" + "d/" * 150 + "b.json")):
            records = {}
            with self.subTest(first=first[:30], length=len(first)), \
                    patch("consumer.waiting.find_record", side_effect=lambda i, r=records: (None, dict(r))), \
                    patch("consumer.waiting.update_record", side_effect=lambda i, r=records, **kw: r.update(kw) or True), \
                    patch("consumer.escalate._decider_proposal", return_value=None), \
                    patch("consumer.precondition.take_recommended", return_value=None), \
                    patch("consumer.escalate._post", return_value=True) as post:
                for path, posts in ((first, 1), (first, 1), (second, 2), (second, 2)):
                    escalate.fail_on_fault(Item("o/r", 1), "implementer", "FAILED", escalate.missing_file_fault(path))
                    self.assertEqual(post.call_count, posts)
                a, b = (escalate.gap_identity(escalate.missing_file_fault(p)) for p in (first, second))
                self.assertNotEqual(a, b)
                self.assertLessEqual(max(len(a), len(b)), escalate._MAX_IDENTITY)
                keys = [f"implementer FAILED: {escalate.fault_cause(escalate.missing_file_fault(p))}"
                        for p in (first, second)]
                self.assertFalse(escalate.same_failure_key(*keys))
                self.assertTrue(escalate.same_failure_key(keys[0], keys[0]))

    def test_missing_files_differing_only_in_trailing_punctuation_are_each_posted(self):
        for first, second in (("/etc/shadow", "/etc/shadow-"), ("/etc/shadow", "/etc/shadow:"),
                              ("/etc/shadow-", "/etc/shadow:"), ("/etc/shadow", "/etc/shadow :-")):
            records = {}
            with self.subTest(first=first, second=second), \
                    patch("consumer.waiting.find_record", side_effect=lambda i, r=records: (None, dict(r))), \
                    patch("consumer.waiting.update_record", side_effect=lambda i, r=records, **kw: r.update(kw) or True), \
                    patch("consumer.escalate._decider_proposal", return_value=None), \
                    patch("consumer.precondition.take_recommended", return_value=None), \
                    patch("consumer.escalate._post", return_value=True) as post, \
                    patch("consumer.precondition.trusted_comments", side_effect=lambda c, **kw: list(c)):
                for path, posts in ((first, 1), (first, 1), (second, 2), (second, 2), (first, 3)):
                    escalate.fail_on_fault(Item("o/r", 1), "implementer", "FAILED", escalate.missing_file_fault(path))
                    self.assertEqual(post.call_count, posts, path)
                    self.assertIn(f"missing file: {path}**", post.call_args.args[1])
                a, b = (escalate.missing_file_fault(p) for p in (first, second))
                self.assertNotEqual(escalate.gap_identity(a), escalate.gap_identity(b))
                keys = [f"implementer FAILED: {escalate.fault_cause(f)}" for f in (a, b)]
                self.assertFalse(escalate.same_failure_key(*keys))
                comments = [{"body": post.call_args.args[1]}]  # the last post is `first`'s
                self.assertTrue(precondition._carries_decision(comments, keys[0], options=False))
                self.assertFalse(precondition._carries_decision(comments, keys[1], options=False))
                rebuilt = precondition._failure_from_comments(Item("o/r", 1), comments)
                self.assertEqual(escalate._entry_key(rebuilt), keys[0])
                self.assertEqual(escalate._failure_identity(rebuilt), escalate._failure_identity(records["failure"]))

    def test_long_missing_file_paths_are_read_back_whole_from_the_comment(self):
        first, second = (f"/srv/{'a' * 220}/{name}" for name in ("one", "two"))
        records = {}
        with patch("consumer.waiting.find_record", side_effect=lambda i: (None, dict(records))), \
                patch("consumer.waiting.update_record", side_effect=lambda i, **kw: records.update(kw) or True), \
                patch("consumer.escalate._decider_proposal", return_value=None), \
                patch("consumer.precondition.take_recommended", return_value=None), \
                patch("consumer.escalate._post", return_value=True) as post, \
                patch("consumer.precondition.trusted_comments", side_effect=lambda c, **kw: list(c)):
            keys, comments = [], []
            for path, posts in ((first, 1), (second, 2)):
                escalate.fail_on_fault(Item("o/r", 1), "implementer", "FAILED", escalate.missing_file_fault(path))
                self.assertEqual(post.call_count, posts)
                keys.append(escalate._entry_key(records["failure"]))
                comments.append({"body": post.call_args.args[1]})
                rebuilt = precondition._failure_from_comments(Item("o/r", 1), comments)
                self.assertEqual(escalate._entry_key(rebuilt), keys[-1])
                self.assertEqual(escalate._failure_identity(rebuilt), escalate._failure_identity(records["failure"]))
            self.assertFalse(escalate.same_failure_key(*keys))
            self.assertTrue(precondition._carries_decision(comments[:1], keys[0], options=False))  # no options: own fault
            self.assertFalse(precondition._carries_decision(comments[:1], keys[1], options=False))
            records["failure"] = rebuilt  # the record was lost and rebuilt from the comment
            escalate.fail_on_fault(Item("o/r", 1), "implementer", "FAILED", escalate.missing_file_fault(second))
        self.assertEqual(post.call_count, 2)

    def test_a_long_deploy_failure_ignores_its_commit_and_keeps_what_follows_the_identity_cut(self):
        def fault(sha, repo):
            detail = f"the {'deploy-' * 15}app.yml deploy of merge commit {sha} failed in {repo}"
            return escalate.Fault(escalate.FAULT_DEPLOY, detail, detail, "x", keep_paths=True)

        one = escalate.gap_identity(fault("deadbeef12", "o/r"))
        self.assertEqual(one, escalate.gap_identity(fault("cafebabe34", "o/r")))
        self.assertNotEqual(one, escalate.gap_identity(fault("deadbeef12", "o/other")))
        self.assertEqual(escalate._repeat_identity(one), one)
        self.assertEqual(escalate._repeat_identity(escalate.fault_cause(fault("deadbeef12", "o/r"))), one)

    def test_long_deploy_and_host_resource_causes_are_read_back_whole_from_the_comment(self):
        def deploy(repo):
            workflow = ".github/workflows/deploy-production-environment-application.yml"
            detail = f"the {workflow} deploy of merge commit deadbeef12 failed in some-organisation/{'long-' * 25}{repo}"
            return escalate.Fault(escalate.FAULT_DEPLOY, detail, detail, "x", keep_paths=True)

        def host(name):
            return escalate.Fault(escalate.FAULT_HOST_RESOURCE, "full", f"/srv/{'a' * 220}/{name}", "x", keep_paths=True)

        for make in (deploy, host):
            records, comments = {}, []
            with self.subTest(kind=make("one").kind), \
                    patch("consumer.waiting.find_record", side_effect=lambda i, r=records: (None, dict(r))), \
                    patch("consumer.waiting.update_record", side_effect=lambda i, r=records, **kw: r.update(kw) or True), \
                    patch("consumer.escalate._decider_proposal", return_value=None), \
                    patch("consumer.precondition.take_recommended", return_value=None), \
                    patch("consumer.escalate._post", return_value=True) as post, \
                    patch("consumer.precondition.trusted_comments", side_effect=lambda c, **kw: list(c)):
                keys = []
                for name, posts in (("one", 1), ("two", 2)):
                    fault = make(name)
                    self.assertGreater(len(escalate.fault_cause(fault)), escalate._MAX_CAUSE)
                    escalate.fail_on_fault(Item("o/r", 1), "deploy", "FAILED", fault)
                    self.assertEqual(post.call_count, posts)
                    keys.append(escalate._entry_key(records["failure"]))
                    comments.append({"body": post.call_args.args[1]})
                    rebuilt = precondition._failure_from_comments(Item("o/r", 1), comments)
                    self.assertEqual(escalate._entry_key(rebuilt), keys[-1])
                    self.assertEqual(escalate._failure_identity(rebuilt), escalate._failure_identity(records["failure"]))
                self.assertFalse(escalate.same_failure_key(*keys))
                asks = fault.kind not in escalate.OWN_CODE_FAULTS  # a failed deploy still offers options
                self.assertEqual("### Option:" in comments[0]["body"], asks)
                self.assertTrue(precondition._carries_decision(comments[:1], keys[0], options=asks))
                self.assertFalse(precondition._carries_decision(comments[:1], keys[1], options=asks))
                records["failure"] = rebuilt  # the record was lost and rebuilt from the comment
                escalate.fail_on_fault(Item("o/r", 1), "deploy", "FAILED", make("two"))
                self.assertEqual(post.call_count, 2)

    def test_a_long_cause_rebuilt_from_its_comment_is_recognised_as_a_repeat(self):
        def exception(n, text):
            fault = escalate.exception_fault(RuntimeError(f"after {n} tries {text}"))
            escalate.fail_on_fault(Item("o/r", 1), "implementer", "ERROR", fault)

        def free_text(n, text):
            escalate.fail(Item("o/r", 1), "loop", "LOOP", f"after {n} tries {text}")

        def spent(n, text):
            cause = f"implementer: after {n} tries {text}"
            escalate.fail(Item("o/r", 1), "budget", "SPENT", cause, identity=cause)

        words = "something went badly wrong " * 12
        for fail in (exception, free_text, spent):
            records = {}
            with self.subTest(fail=fail.__name__), \
                    patch("consumer.waiting.find_record", side_effect=lambda i, r=records: (None, dict(r))), \
                    patch("consumer.waiting.update_record", side_effect=lambda i, r=records, **kw: r.update(kw) or True), \
                    patch("consumer.escalate._decider_proposal", return_value=None), \
                    patch("consumer.precondition.take_recommended", return_value=None), \
                    patch("consumer.escalate._post", return_value=True) as post, \
                    patch("consumer.precondition.trusted_comments", side_effect=lambda c, **kw: list(c)):
                fail(9, words)
                comments = [{"body": post.call_args.args[1]}]
                for n in (9, 1000):
                    records["failure"] = precondition._failure_from_comments(Item("o/r", 1), comments)
                    fail(n, words)
                    self.assertEqual(post.call_count, 1, n)
                records["failure"] = precondition._failure_from_comments(Item("o/r", 1), comments)
                fail(9, "another thing broke " * 15)
                self.assertEqual(post.call_count, 2)

    def test_a_decision_for_another_missing_file_is_not_this_failures(self):
        def key(fault):
            return f"implementer FAILED: {escalate.fault_cause(fault)}"

        with patch("consumer.precondition.trusted_comments", side_effect=lambda c, **kw: list(c)):
            for a, b in (("/etc/fleet/creds.json", "/srv/other/token.pem"), ("/etc/c1.json", "/etc/c2.json"),
                         (f"/etc/{'a' * 250}", f"/srv/{'a' * 250}")):
                first, second = (key(escalate.missing_file_fault(p))[:220] for p in (a, b))
                comments = [{"body": f"Needs a person: **{first}**\n### Option: a"}]
                with self.subTest(a=a[:30]):
                    self.assertTrue(precondition._carries_decision(comments, first))
                    self.assertFalse(precondition._carries_decision(comments, second))
        old, new = (f"deploy FAILED: deploy failure: the d.yml deploy of merge commit {s} failed in o/r"
                    for s in ("deadbeef12", "cafebabe34"))
        self.assertTrue(escalate.same_failure_key(old, new))
        self.assertFalse(escalate.same_failure_key(old, new.replace("o/r", "o/other")))

    def test_a_cause_containing_double_asterisks_is_read_back_whole(self):
        for text in ("a ** b", "no match for src/**/x", "**bold** then more", "ends in **", "2 ** 8 and **"):
            with self.subTest(text=text), \
                    patch("consumer.waiting.find_record", return_value=(None, None)), \
                    patch("consumer.waiting.update_record") as record, \
                    patch("consumer.escalate._decider_proposal", return_value=None), \
                    patch("consumer.precondition.take_recommended", return_value=None), \
                    patch("consumer.escalate._post", return_value=True) as post, \
                    patch("consumer.precondition.trusted_comments", side_effect=lambda c, **kw: list(c)):
                escalate.fail_on_fault(Item("o/r", 1), "implementer", "ERROR", escalate.exception_fault(RuntimeError(text)))
                entry = record.call_args.kwargs["failure"]
                self.assertEqual(entry["cause"], f"exception: RuntimeError: {text}")
                posted = post.call_args.args[1]
                for body in (posted, posted.replace("\n", "\r\n")):
                    comments = [{"body": body}]
                    self.assertTrue(precondition._carries_decision(comments, escalate._entry_key(entry), options=False))
                    rebuilt = precondition._failure_from_comments(Item("o/r", 1), comments)
                    self.assertEqual(rebuilt["cause"], entry["cause"])

    def test_a_readable_cause_keeps_a_count_per_unit(self):
        cause = "rate limit of 100/hour hit, 5xx on 2/api at 1.5/sec or 10MB/s."
        self.assertEqual(escalate._readable(cause + " in /var/x/work"), cause + " in")

    def test_a_readable_cause_keeps_slash_joined_words_and_quantities(self):
        for cause in ("OSError: I/O error", "used 5/10GB", "the read/write and/or CI/CD step failed",
                      "5%/hour, (s)he gave n/a", "consumer/escalate.py differs in owner/repo",
                      "no answer from https://example.com/a/b"):
            with self.subTest(cause=cause):
                self.assertEqual(escalate._readable(cause), cause)

    def test_a_readable_cause_drops_a_rooted_path(self):
        for path in ("/var/w9", "~/work/x", "./a/b", "../a/b/"):
            for before, after in (("failed in {} today", "failed in today"), ("failed (dir={})", "failed (dir=)")):
                with self.subTest(path=path, before=before):
                    self.assertEqual(escalate._readable(before.format(path)), after)

    def test_long_causes_differing_in_a_numbers_width_are_the_same_failure(self):
        for tail in ("word " * 60, "x" * 250, "see deadbeef12 " * 30, "100/hour " * 40):
            keys = [f"loop LOOP: {f'ran {n} times, {tail}'[:200]}" for n in (9, 1000)]
            with self.subTest(tail=tail[:20]), \
                    patch("consumer.precondition.trusted_comments", side_effect=lambda c, **kw: list(c)):
                comments = [{"body": f"Needs a person: **{keys[0]}**\n### Option: a"}]
                self.assertTrue(precondition._carries_decision(comments, keys[1]))
                self.assertTrue(precondition._carries_decision(comments, keys[0]))
                self.assertFalse(precondition._carries_decision(comments, keys[1].replace("ran", "died")))
        short, long = "loop LOOP: ran 9 times", f"loop LOOP: ran 9 times {'word ' * 60}"[:211]
        self.assertFalse(escalate.same_failure_key(short, long))

    def test_long_causes_match_at_every_cut_offset_whatever_the_width_difference(self):
        text = "the files list is at the cap and the run cannot go on so a person has to look at it " * 3
        for small, big in ((9, 10), (9, 1000), (1, 1000000)):
            for pad in range(60):
                a, b = (f"loop LOOP: {f'ran {n} times {chr(113) * pad} {text}'[:200]}".rstrip(" :")
                        for n in (small, big))
                with self.subTest(big=big, pad=pad):
                    self.assertTrue(escalate.same_failure_key(a, b))
                    self.assertTrue(escalate.same_failure_key(b, a))
                    self.assertFalse(escalate.same_failure_key(a, b.replace("ran", "died")))

    def test_long_causes_ending_in_different_unbroken_tokens_are_different_failures(self):
        a, b = (f"loop LOOP: {f'ran 9 times {c * 250}'[:200]}" for c in "AB")
        self.assertFalse(escalate.same_failure_key(a, b))

    def test_long_causes_cut_inside_a_differing_hash_or_path_are_the_same_failure(self):
        for first, second in (("abcdef1234567890", "fedcba0987654321"), ("src/one/file", "lib/two/other")):
            for pad in range(40):
                a, b = (f"loop LOOP: {f'{chr(113) * pad} ' + f'at {token} then stopped ' * 20}"[:211].rstrip(" :")
                        for token in (first, second))
                with self.subTest(first=first, pad=pad):
                    self.assertTrue(escalate.same_failure_key(a, b))

    def test_a_fault_cause_keeps_its_numbers_and_its_repeat_ignores_them(self):
        def full(n):
            return escalate.exception_fault(OSError(28, f"No space left on device after {n} writes"))

        records = {}
        with patch("consumer.waiting.find_record", side_effect=lambda i: (None, dict(records))), \
                patch("consumer.waiting.update_record", side_effect=lambda i, **kw: records.update(kw) or True), \
                patch("consumer.escalate._decider_proposal", return_value=None), \
                patch("consumer.precondition.take_recommended", return_value=None), \
                patch("consumer.escalate._post", return_value=True) as post, \
                patch("consumer.escalate.log") as logged:
            escalate.fail_on_fault(Item("o/r", 1), "implementer", "ERROR", full(3000))
            cause = "exception: OSError: [Errno 28] No space left on device after 3000 writes"
            self.assertEqual(records["failure"]["cause"], cause)
            self.assertIn(f"**implementer ERROR: {cause}**", post.call_args.args[1])
            self.assertIn(cause, logged.call_args.args[0])
            self.assertEqual(records["failure"]["identity"],
                             "exception: OSError: [Errno ] No space left on device after writes")
            escalate.fail_on_fault(Item("o/r", 1), "implementer", "ERROR", full(12))
        self.assertEqual(post.call_count, 1)
        self.assertIn("after 12 writes", records["failure"]["cause"])

    def test_a_repeat_ignores_the_numbers_in_the_cause(self):
        long = "x" * 190
        for before, after in (("failed after 9 tries", "failed after 10 tries"),
                              (f"after 9 tries {long}", f"after 1000 tries {long}")):
            for legacy in (False, True):
                with self.subTest(before=before[:30], legacy=legacy):
                    records = {}
                    with patch("consumer.waiting.find_record", side_effect=lambda i, r=records: (None, dict(r))), \
                            patch("consumer.waiting.update_record", side_effect=lambda i, r=records, **kw: r.update(kw) or True), \
                            patch("consumer.escalate._decider_proposal", return_value=None), \
                            patch("consumer.precondition.take_recommended", return_value=None), \
                            patch("consumer.escalate._post", return_value=True) as post:
                        escalate.fail(Item("o/r", 1), "merge", "FAILED", before)
                        if legacy:  # a record written before: the cause stored with its numbers stripped
                            records["failure"] = {"agent": "merge", "outcome": "FAILED",
                                                  "cause": escalate._normalise(before, False)[:200]}
                        escalate.fail(Item("o/r", 1), "merge", "FAILED", after)
                    self.assertEqual(post.call_count, 1)
                    self.assertTrue(records["failure"]["cause"].startswith(after[:30]))

    def test_a_reroute_finds_the_decision_posted_with_other_numbers(self):
        comments = [{"author": {"login": "x"}, "body": "Needs a person: **loop LOOP: ran 9 times**\n### Option: a"}]
        with patch("consumer.precondition.trusted_comments", side_effect=lambda c, **kw: list(c)):
            self.assertTrue(precondition._carries_decision(comments, "loop LOOP: ran 10 times"))
            self.assertFalse(precondition._carries_decision(comments, "loop LOOP: crashed 10 times"))

    def test_host_resource_deferral_files_a_gap_with_detail_and_done_when(self):
        from consumer import tmp_hygiene
        with patch.object(tmp_hygiene, "usage_percent", return_value=(97.0, 10.0)), \
                patch.object(tmp_hygiene, "reap_stale", return_value=(0, 0)):
            self.assertFalse(tmp_hygiene.guard_dispatch())
        self.assertEqual(len(self.gh.issues), 1)
        body = self.gh.issues[0]["body"]
        self.assertIn(f"{tmp_hygiene.work_root()} space 97%", body)
        self.assertIn("### Done-when\n- [ ] ", body)
        self.assertIn("within the headroom limits", body)
        self.assertEqual(self.transitions, [(Item(FLEET, 100), "needs-human")])

    def test_host_resource_title_names_the_work_root_not_the_system_temp_dir(self):
        title = escalate.gap_title(escalate.gap_identity(escalate.host_resource_fault("full")))
        self.assertEqual(title, "FLEET FAULT (Critical): host resource: work root filesystem space or inodes above "
                                "the headroom threshold")

    def test_host_resource_deferral_reuses_a_gap_open_under_the_old_title(self):
        old = "host resource: /tmp space or inodes above the headroom threshold"
        for title in (f"FLEET FAULT (Critical): {old}", f"FLEET FAULT (Low): {old}"):  # as filed, and re-graded
            with self.subTest(title=title):
                self.gh.issues[:] = [{"number": 7, "title": title, "body": f"Gap identity: `{old}`",
                                      "user": {"login": "biffo-fleet[bot]", "type": "Bot"}}]
                self.assertEqual(escalate.file_fault_gap(escalate.host_resource_fault("disk full")), 7)
                self.assertEqual(len(self.gh.issues), 1)
                self.assertEqual(self.transitions, [])

    def test_missing_credential_file_error_is_needs_human_and_files_nothing(self):
        from consumer.credentials import MissingFileError
        from consumer import poll, issue_state
        err = MissingFileError("credentials file does not exist: /etc/fleet/c.json", "/etc/fleet/c.json")
        with patch("consumer.poll.current_issue_labels", return_value={issue_state.STATE_IN_PROGRESS}), \
                patch("consumer.poll.lease.hold") as hold, patch("consumer.implement.post_comment_on_issue"), \
                patch("consumer.routes.finish_route"), patch("consumer.escalate.fail", return_value=True) as failed:
            hold.return_value.__enter__.return_value = True
            with self.assertRaises(MissingFileError):
                with poll._claimed_work("o/r", 7):
                    raise err
        self.assertEqual(failed.call_args.args[0], Item("o/r", 7))
        self.assertIn("/etc/fleet/c.json", failed.call_args.args[3])
        self.assertEqual(self.gh.issues, [])
        self.assertEqual(self.waits, [])
        self.assertTrue(all(s != "needs-human" for _, s in self.transitions))

    def test_self_deploy_draining_deferral_files_no_gap(self):
        from consumer import poll, issue_state, pool
        with patch("consumer.poll.current_issue_labels", return_value={issue_state.STATE_IN_PROGRESS}), \
                patch("consumer.poll.lease.hold") as hold, patch("consumer.implement.post_comment_on_issue") as post:
            hold.return_value.__enter__.return_value = True
            with self.assertRaises(pool.AgentDeferred):
                with poll._claimed_work("o/r", 7):
                    raise pool.AgentDeferred("self-deploy draining")
        post.assert_not_called()
        self.assertEqual(self.gh.issues, [])
        self.assertEqual(self.waits, [])

class ReleaseTest(unittest.TestCase):
    def test_closing_the_gap_issue_releases_its_waiters_to_ready(self):
        fake = WaitGitHub({("o/r", 5): {"labels": ["fleet-in-progress"]}, (FLEET, 100): {}})
        with fake:
            with patch("consumer.waiting.load_enabled_repos", return_value=["o/r", FLEET]), \
                    patch("consumer.waiting._referencing_prs", return_value=[]), \
                    patch("consumer.waiting._closing_commit", return_value=""):  # closed with no change to run
                self.assertTrue(waiting.wait_on(Item("o/r", 5), [f"{FLEET}#100"], "fleet gap: x"))
                self.assertEqual(fake.transitions[-1], ("o/r", 5, "waiting"))
                fake.issues[(FLEET, 100)]["state"] = "closed"
                waiting.recheck_waiters(FLEET, 100)
        self.assertEqual(fake.transitions[-1], ("o/r", 5, "ready"))


class DecideTest(unittest.TestCase):
    def test_a_decision_posts_the_proposal_and_parks_at_needs_human(self):
        with patch("consumer.decision.post_decision_proposal", return_value="options proposed, labelled needs-human") as prop, \
                patch("consumer.escalate.post_issue_comment") as diag:
            r = escalate.decide(Item("o/r", 4), context="c", reserved="r", fallback_comment="d", workdir=__import__("pathlib").Path("/w"))
        prop.assert_called_once()
        diag.assert_not_called()
        self.assertTrue(r)
        self.assertEqual(r.proposed, "options proposed, labelled needs-human")

    def test_no_usable_proposal_posts_the_diagnosis_and_still_parks(self):
        with patch("consumer.decision.post_decision_proposal", return_value=None), \
                patch("consumer.escalate.transition", return_value=True) as t, \
                patch("consumer.escalate.post_issue_comment") as diag:
            r = escalate.decide(Item("o/r", 4), context="c", reserved="r", fallback_comment="diagnosis",
                                workdir=__import__("pathlib").Path("/w"))
        diag.assert_called_once_with("o/r", 4, decision.with_action("diagnosis"))
        t.assert_called_once_with(Item("o/r", 4), "needs-human")
        self.assertTrue(r)


@pr_names_no_issue
class DecisionRoutesTest(unittest.TestCase):
    """Every DECISION route ends at needs-human with the decider's proposal comment posted. No other route
    reaches the decider: a fleet failure is needs-human (consumer/test_needs_human.py)."""

    def setUp(self):
        p = patch("consumer.waiting.unacted_answer", return_value=None)
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.decision.owner_input", return_value=OwnerInput([], ""))
        p.start()
        self.addCleanup(p.stop)

    def test_each_decision_route_posts_a_proposal_and_parks(self):
        from pathlib import Path

        from consumer.routes import DECISION, ROUTES
        from consumer.test_decision import PROPOSAL
        routes = [(k, r) for k, r in ROUTES.items() if r.human == DECISION]
        self.assertEqual(len(routes), 6)  # verification outcomes (10-09) and epic validation (10-10) left needs-human
        for (agent, outcome), r in routes:
            with self.subTest(agent=agent, outcome=outcome):
                posted, parked = [], []
                with patch("consumer.decision.run_decider", return_value=PROPOSAL), \
                        patch("consumer.decision._post_comment", side_effect=lambda repo, n, body: posted.append(body) or True), \
                        patch("consumer.transition.transition", side_effect=lambda i, st: parked.append((i, st)) or True), \
                        patch("consumer.decision.transition", side_effect=lambda i, st: parked.append((i, st)) or True), \
                        patch("consumer.routes.finish_route"), \
                        patch("consumer.escalate.post_issue_comment") as diag:
                    res = escalate.decide(Item("o/r", 4, r.kind), context="c", reserved="r", fallback_comment="diag",
                                          agent=agent, outcome=outcome, workdir=Path("/w"))
                self.assertTrue(res)
                self.assertEqual(len(posted), 1)
                self.assertIn("### Option:", posted[0])
                self.assertIn("**Recommended**", posted[0])
                self.assertEqual([st for _, st in parked], ["needs-human"])
                diag.assert_not_called()


class ApprovalAskTest(unittest.TestCase):
    """#1227: an ask whose answer is an approving review says so first, in full, and offers no options in its place."""

    LONG = "x" * 2500

    def park(self, outcome, detail, prior=None):
        """decide.needs_human() through the real escalate.fail(); returns the one comment posted."""
        from consumer import decide as D

        record = {"failure": prior} if prior else {}
        with patch("consumer.waiting.find_record", return_value=(1, record)), \
                patch("consumer.waiting.update_record", return_value=True), \
                patch("consumer.transition.transition", return_value=True), \
                patch("consumer.escalate._decider_proposal") as decider, \
                patch("consumer.escalate._post", return_value=True) as post:
            result = D.needs_human("o/r", 7, "SURVIVES: held", "merge", outcome, f"{outcome} cause", detail)
        decider.assert_not_called()
        self.assertEqual(result.action, D.ACTION_NEEDS_HUMAN)
        return post.call_args.args[1]

    def sign_off(self, body=None):
        from consumer import decide as D

        return D.format_bounds_ask(["fleet-bounds.yml"], False, body or f"### Bounds change\n{self.LONG}")

    def assert_approval_ask(self, body, detail):
        from consumer.decision_options import ACTION_LEAD

        first = body.splitlines()[0]
        self.assertTrue(first.startswith(f"{ACTION_LEAD} approve this PR on its current head"), first)
        for absent in ("<details>", "### Option:", "Redesign", "Recommended", "could not take this step"):
            self.assertNotIn(absent, body)
        self.assertIn(detail, body)
        self.assertTrue(liveness.is_decision([{**OwnerActionFirstTest.BOT, "body": body}]))

    def test_the_bounds_sign_off_comment_asks_for_the_approval_and_nothing_else(self):
        for shrink in (False, True):
            with self.subTest(shrink=shrink):
                ask = self.sign_off() if not shrink else "**DECISION for the owner: approve shrink** -- " + self.LONG
                self.assert_approval_ask(self.park("BOUNDS_SIGN_OFF", ask), ask)

    def test_a_missing_required_review_asks_for_the_review_then_a_reply(self):
        detail = "Prosecutor verdict **SURVIVES**, but could not merge: a required review is missing. " + self.LONG
        body = self.park("REVIEW_REQUIRED", detail)
        self.assert_approval_ask(body, detail)
        self.assertIn("then reply here", body.splitlines()[0])

    def test_the_startup_reroute_keeps_the_ask_and_replaces_an_older_generic_one(self):
        # Prose that resolve() would otherwise read as a blocker to wait on.
        ask = self.sign_off("### Bounds change\nadds a primitive; waiting on #12")
        current = self.park("BOUNDS_SIGN_OFF", ask)
        key = "merge BOUNDS_SIGN_OFF: BOUNDS_SIGN_OFF cause"
        old = f"Needs a person: **{key}**\n\n### Option: Redesign **Recommended**\nx\n\n{ask}"
        item = Item("o/r", 7, "pr")
        for comment, posts in ((current, 0), (old, 1)):
            with self.subTest(posts=posts), \
                    patch("consumer.precondition.resolve") as resolve, \
                    patch("consumer.escalate._decider_proposal") as decider, \
                    patch("consumer.escalate._post", return_value=True) as post:
                comments = [{**OwnerActionFirstTest.BOT, "body": comment}]
                failure = precondition._failure_from_comments(item, comments)
                precondition._reroute_failure(item, failure, comments)
                resolve.assert_not_called()
                decider.assert_not_called()
                self.assertEqual(post.call_count, posts)
                if posts:
                    self.assert_approval_ask(post.call_args.args[1], "waiting on #12")


class OwnerActionFirstTest(unittest.TestCase):
    """#1163: every comment posted with `needs-human` opens with one line naming the owner's action; a fault in the
    fleet's own code offers no Redesign or Close; comments with and without that line are read back the same way."""

    BOT = {"author": {"login": "biffo-fleet[bot]", "type": "Bot"}}

    def first_line(self, body):
        return next(line for line in body.splitlines() if line.strip())

    def assert_action_first(self, body, lead=None):
        from consumer.decision_options import ACTION_LEAD

        self.assertTrue(self.first_line(body).startswith(lead or ACTION_LEAD), body[:200])

    def test_every_needs_human_writer_opens_with_the_owners_action(self):
        from types import SimpleNamespace as NS

        from consumer import epic, owner_only, owner_steps
        from consumer.decision import DecisionOptions
        from consumer.decision_options import DecisionOption

        bodies = {
            "failure (issue)": escalate.format_failure_comment("implementer RETRIES_EXHAUSTED: x", "d"),
            "failure (PR)": escalate.format_failure_comment("prosecutor UNVERIFIED: x", "d", kind="pr"),
            "own-code fault": escalate.format_failure_comment("implementer ERROR: exception: x", "d", fault=True),
            "epic reserved decision": epic.format_needs_decision_comment("why"),
            "epic plan": epic.format_plan_comment("### Milestone 1: x"),
        }
        options = DecisionOptions("Which?", [DecisionOption("A", "a", True), DecisionOption("B", "b", False)])
        posted = []
        with patch("consumer.decision._propose", return_value=NS(waiting=None, value=options)), \
                patch("consumer.decision._newer_owner_comment", return_value=None), \
                patch("consumer.waiting.unacted_answer", return_value=None), \
                patch("consumer.decision.transition", return_value=True), \
                patch("consumer.decision._post_comment", side_effect=lambda r, n, b: posted.append(b) or True):
            decision.post_decision_proposal("o/r", 4, "c", "r", workdir="/w")
            decision.post_decision_proposal("o/r", 5, "c", "r", workdir="/w", kind="pr")
        bodies["decider proposal (issue)"], bodies["decider proposal (PR)"] = posted
        with patch("consumer.decision.post_decision_proposal", return_value=None), \
                patch("consumer.escalate.transition", return_value=True), \
                patch("consumer.escalate.post_issue_comment") as diag:
            escalate.decide(Item("o/r", 4), context="c", reserved="r", fallback_comment="diagnosis", workdir="/w")
            escalate.decide(Item("o/r", 4), reserved="r", fallback_comment="Q?\n\n### Option: A\na", propose=False)
        bodies["decide fallback"], bodies["decide fixed options"] = (c.args[2] for c in diag.call_args_list)
        with patch("consumer.waiting.transition", return_value=True), patch("consumer.waiting._run") as run, \
                patch("consumer.waiting.env_for", return_value={}):
            waiting._park(Item("o/r", 4), "This wait can never be met.")
        bodies["park"] = run.call_args.args[0][run.call_args.args[0].index("--body") + 1]
        for name, body in bodies.items():
            with self.subTest(writer=name):
                self.assert_action_first(body)
        self.assertIn("option", self.first_line(bodies["decider proposal (issue)"]).lower())
        self.assertIn("review this PR", self.first_line(bodies["decider proposal (PR)"]))
        self.assertIn("Approved", self.first_line(bodies["epic plan"]))
        # An owner action's checklist (#1017) already opens with its own action line.
        self.assert_action_first(owner_only.format_ask(f"{owner_steps.LEAD} run the probe."), owner_steps.LEAD)

    def test_a_fault_in_the_fleets_own_code_never_offers_redesign_or_close(self):
        records = {}
        with patch("consumer.waiting.find_record", return_value=(None, None)), \
                patch("consumer.waiting.update_record", side_effect=lambda i, **kw: records.update(kw) or True), \
                patch("consumer.escalate.transition", return_value=True), \
                patch("consumer.escalate._decider_proposal") as decider, \
                patch("consumer.precondition.take_recommended", return_value=None), \
                patch("consumer.escalate._post", return_value=True) as post:
            for fault in (escalate.exception_fault(OSError("No space left on device")),
                          escalate.missing_file_fault("/etc/fleet/creds.json"),
                          escalate.host_resource_fault("/tmp space 97%")):
                with self.subTest(kind=fault.kind):
                    escalate.fail_on_fault(Item("o/r", 1), "implementer", "ERROR", fault)
                    body = post.call_args.args[1]
                    self.assertNotIn("### Option:", body)
                    for option in (escalate.REDESIGN_OPTION, escalate.CLOSE_OPTION):
                        self.assertNotIn(f"Option: {option}", body)
                    self.assertTrue(records["failure"]["fault"])
        decider.assert_not_called()

    def test_old_and_new_layouts_are_read_back_the_same(self):
        from consumer import decision_reply, liveness
        from consumer.decision import DECISION_COMMENT_MARKER, with_action

        key = "implementer RETRIES_EXHAUSTED: the tests fail"
        failure_new = escalate.format_failure_comment(key, "FAILED test_x")
        failure_old = failure_new.split("\n\n", 1)[1]
        self.assertTrue(failure_old.startswith("Needs a person:"))
        proposal_old = f"{DECISION_COMMENT_MARKER} -- labelled needs-human\n\n**Decision:** x\n\n### Option: A\na"
        proposal_new = with_action(proposal_old)
        with patch("consumer.precondition.trusted_comments", side_effect=lambda c, **kw: list(c)), \
                patch("consumer.decision_reply.trusted_comments", side_effect=lambda c, **kw: list(c)), \
                patch("consumer.liveness.trusted_comments", side_effect=lambda c, **kw: list(c)):
            for layout, failure, proposal in (("old", failure_old, proposal_old), ("new", failure_new, proposal_new)):
                with self.subTest(layout=layout):
                    rebuilt = precondition._failure_from_comments(Item("o/r", 1), [{**self.BOT, "body": failure}])
                    self.assertEqual((rebuilt["agent"], rebuilt["outcome"]), ("implementer", "RETRIES_EXHAUSTED"))
                    self.assertTrue(precondition._carries_decision([{**self.BOT, "body": failure}], key))
                    self.assertTrue(decision_reply.is_proposal({**self.BOT, "body": proposal}, None))
                    self.assertTrue(liveness.is_decision([{**self.BOT, "body": proposal}]))


if __name__ == "__main__":
    unittest.main()
