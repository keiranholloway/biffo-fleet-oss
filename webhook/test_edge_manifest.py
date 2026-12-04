"""The edge's forwarded event/action pairs are exactly the manifest's event_handlers."""
import unittest

from consumer import bounds
from webhook import rules


def drift(edge, manifest) -> list[str]:
    return [f"edge forwards {p} but the manifest lacks it" for p in sorted(set(edge) - set(manifest))] + \
           [f"manifest handles {p} but the edge does not forward it" for p in sorted(set(manifest) - set(edge))]


class EdgeMatchesManifestTest(unittest.TestCase):
    def test_edge_pairs_equal_manifest_event_handlers(self):
        manifest = bounds.load_manifest(bounds.REPO_ROOT)["event_handlers"]
        self.assertEqual(drift(rules.forwarded_pairs(), manifest), [])

    def test_drift_is_detected_on_either_side(self):
        manifest = bounds.load_manifest(bounds.REPO_ROOT)["event_handlers"]
        self.assertTrue(drift(rules.forwarded_pairs() | {"issues/transferred"}, manifest))
        self.assertTrue(drift(rules.forwarded_pairs(), [*manifest, "release/published"]))

    def test_forwarded_pairs_are_what_should_forward_does(self):
        for pair in rules.forwarded_pairs():
            event, action = pair.split("/")
            payload = {"action": action, "repository": {"default_branch": "main"}, "ref": "refs/heads/main",
                       "workflow_run": {"conclusion": "failure"}, "label": {"name": "ready"}, "comment": {"user": {"login": "k", "type": "User"}}}
            self.assertTrue(rules.should_forward(event, payload)[0], pair)
            if action != "*":
                payload["action"] = "zzz-not-handled"
                self.assertFalse(rules.should_forward(event, payload)[0], pair)


if __name__ == "__main__":
    unittest.main()
