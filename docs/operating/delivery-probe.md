# Probing the webhook delivery log

GitHub keeps a log of the webhook deliveries it made for an App. `biffo-fleet delivery-probe` reports
whether that log could replace the SQS ingress. (The fleet can read it as its event source: see
[Running without AWS](running.md#running-without-aws).)

The probe is read-only. It signs a JWT with the App's private key, sends only `GET` requests
(`/app/hook/deliveries` and `/app/hook/deliveries/{id}`) and never requests a redelivery. It prints
no payload content, header value, token or key: only counts, status codes, timestamps, event names
and yes/no answers.

## Running it

Run it as the Unix user that holds the App key, with the fleet's config:

```sh
biffo-fleet delivery-probe
```

| Option | Default | Meaning |
|---|---|---|
| `--max-pages` | 100 | Most pages of 100 deliveries to list. If the cap is hit, the age of the log is reported as a lower bound; raise it. |
| `--samples` | 3 | Single deliveries fetched per event, and redeliveries. The oldest delivery is always fetched too. |

It exits 0 when every request succeeded, whatever the answer, and 1 otherwise. A failed request is
shown by its HTTP status only. Every run spends API requests: one per page and one per fetched
delivery.

## Reading the report

| Section | What it tells you |
|---|---|
| How far back the log goes | Newest and oldest delivery, the age of the oldest, and the status codes the webhook URL answered with. |
| Events declared in `consumer/app_spec.py` | Deliveries per event. `NOT SEEN` can simply mean nothing of that kind happened in the window. |
| Single deliveries | How many fetched deliveries have the full request payload and the `X-GitHub-Event`, `X-GitHub-Delivery` (GUID) and `X-Hub-Signature-256` headers. A payload counts as full when it is a non-empty object whose `action` and repository match the listing. |
| Redeliveries | How many entries are flagged `redelivery`, and whether they share a GUID with a listed original. |
| Paging | Pages read, page sizes, whether the end was reached, ordering and repeats. |
| API rate limit | What GitHub's rate-limit headers said on the last answer. |

The last line answers the question:

- **YES**: every declared event appears, and every fetched delivery has the full payload, event and
  GUID. The signature is reported but not required, because the log returns the payload as parsed
  JSON and not as the signed bytes.
- **NO**: some fetched delivery lacks the payload, the event header or the GUID header.
- **INCONCLUSIVE**: the log is empty, an event was not seen, or a request failed. The line says which.

The probe cannot create a redelivery. To see how one is represented, press **Redeliver** yourself on
a delivery under the App's settings (**Advanced**), then run the probe again.

## Testing an App whose webhook URL never answers

This checks that deliveries are still logged when nothing receives them. Use a **throwaway App** and
a throwaway repository. Do not change the webhook URL of the live App.

1. Create the throwaway App with its own config file, so the live config and key are not touched.
   `192.0.2.1` is a reserved documentation address (TEST-NET-1) that nothing answers on. The App
   name must be unique on GitHub.

    ```sh
    export BIFFO_FLEET_CONFIG="$HOME/.config/biffo-fleet-probe/config.toml"
    biffo-fleet init --owner acme --name acme-delivery-probe --webhook-url https://192.0.2.1/webhook
    ```

    Keep `BIFFO_FLEET_CONFIG` exported in this shell for every command below. Do not run
    `biffo-fleet run` or `service install` with it.

2. Install the App on the throwaway repository only (the App's settings page, **Install App**).

3. Create test events in that repository, one for each event the App subscribes to:

    | Event | How to create it |
    |---|---|
    | `issues` | Open an issue. |
    | `issue_comment` | Comment on it. |
    | `push` | Push a commit to a new branch. |
    | `pull_request` | Open a pull request from that branch. |
    | `workflow_run`, `check_suite` | Have a GitHub Actions workflow in the repository that runs on `push`, and let it finish. |

4. Wait a few minutes for the deliveries to time out, then probe:

    ```sh
    biffo-fleet delivery-probe
    ```

    Every declared event should be listed, with status codes that show the URL did not answer, and
    the fetched deliveries should still have their payload and headers.

5. Check that GitHub has not disabled the hook. Some time later (a day or more), create more events,
   run the probe again and confirm the newest delivery is one of the new ones. Also confirm that
   **Active** is still ticked under **Webhook** in the App's settings. Running the probe again after
   a few days shows how long old deliveries are kept.

6. Clean up: delete the App from its settings page (**Advanced**, **Delete GitHub App**), delete the
   throwaway repository, then remove the throwaway config and key:

    ```sh
    unset BIFFO_FLEET_CONFIG
    rm -rf "$HOME/.config/biffo-fleet-probe"
    ```
