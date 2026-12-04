# Queue-age alarm (outside the poller)

Every alarm inside the poller is silent when the poller is down or
crash-looping. This root watches the event queue's
`ApproximateAgeOfOldestMessage` from CloudWatch, which grows whenever nothing
is consuming. It is separate from the ingress module and can be absorbed into
it later.

Creates exactly: one SNS topic, one email subscription, one CloudWatch alarm.
The alarm fires when the age is above 600 s for 2 consecutive 5-minute
periods; missing data is not breaching (an idle, empty queue never alarms).
The topic is notified on ALARM and on OK.

## Variables

| Name | Description |
| --- | --- |
| `queue_name` | Name of the existing queue (e.g. `biffo-fleet-v2-prosecutor-events`), not its URL |
| `region` | AWS region of the queue (e.g. `eu-west-1`) |
| `notification_email` | Address to notify. No default; never commit it |

## Apply

The fleet never applies infrastructure; the owner does.

```
cd deploy/alarms
terraform init
terraform plan  -var queue_name=biffo-fleet-v2-prosecutor-events -var region=eu-west-1 -var notification_email=you@example.com
terraform apply -var queue_name=biffo-fleet-v2-prosecutor-events -var region=eu-west-1 -var notification_email=you@example.com
```

## Confirm the subscription

SNS sends a "AWS Notification - Subscription Confirmation" email to the
address after apply. Open it and click **Confirm subscription**. Until then
the subscription is `PendingConfirmation` and no alarm email is delivered.
Check with:

```
aws sns list-subscriptions-by-topic --region eu-west-1 --topic-arn <topic arn>
```
