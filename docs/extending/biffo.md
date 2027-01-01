# Example: the `biffo` extension

`consumer/extensions/biffo/` carries the features specific to repos built on the biffo-template.
It is off unless enabled (`[extensions] enabled = ["biffo"]`) and is turned on by default when
`[repos] template` is set.

| Module | Hook(s) it serves | What it does |
|---|---|---|
| `core_upgrade.py` | `classify_issue`, `wait_before_implement`, `run_classified`, `after_classified_run`, `close_condition` | Runs the template's core upgrade for a repo's core-staleness issue, and closes the issue by code once the default branch has the release it names. |
| `template_routing.py` | `route_owned_paths`, `route_refused_pr`, `triage_bounce` | Files template-owned changes upstream and waits on them; bounces unusable routed issues back. |
| `core_wait.py` | `wait_reason`, `post_merge_met`, `filter_unmet`, `wait_note`, `on_upstream_wait_met` | A closed template change is not "met" for an instance until its core contains it. |
| `pg_test_dsn.py` | `push_env` | Provides the Postgres test lane's DSN for pushes. |
| `live_credentials.py` | `agent_env`, `environment_brief_lines` | Live-test credentials for the verifier. |
| `skills/biffo-feature-plan` | `agent_brief_additions` | A skill for planning a feature against the template. |
| `bin/live-signin.sh`, `bin/live-write.sh` | (verifier helpers) | Live sign-in and dev-write helpers. |

## The shape of an extension

```python
# consumer/extensions/example/__init__.py
from consumer.extensions import Extension


class ExampleExtension(Extension):
    name = "example"

    def agent_brief_additions(self, agent, repo):
        return "\n\nThis repo uses the example conventions.\n" if agent == "implementer" else ""
```

```python
# consumer/extensions/__init__.py
AVAILABLE = {
    "biffo": "consumer.extensions.biffo:BiffoExtension",
    "example": "consumer.extensions.example:ExampleExtension",
}
```

```toml
# config.toml
[extensions]
enabled = ["example"]
```

Import an extension's modules lazily inside its hook methods, as `biffo` does, so a disabled
extension costs nothing and the core never depends on it.
