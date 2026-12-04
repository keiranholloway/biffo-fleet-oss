resource "aws_sns_topic" "queue_age" {
  name = "${var.queue_name}-queue-age-alarm"
}

resource "aws_sns_topic_subscription" "email" {
  topic_arn = aws_sns_topic.queue_age.arn
  protocol  = "email"
  endpoint  = var.notification_email
}

# The backlog grows whenever the poller is not consuming, so this fires even
# when the poller is down and none of its own alarms can run.
resource "aws_cloudwatch_metric_alarm" "queue_age" {
  alarm_name          = "${var.queue_name}-oldest-message-age"
  alarm_description   = "Oldest message in ${var.queue_name} is older than 600s for 2 consecutive 5-minute periods: the poller is not consuming."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateAgeOfOldestMessage"
  statistic           = "Maximum"
  comparison_operator = "GreaterThanThreshold"
  threshold           = 600
  period              = 300
  evaluation_periods  = 2
  treat_missing_data  = "notBreaching"

  dimensions = {
    QueueName = var.queue_name
  }

  alarm_actions = [aws_sns_topic.queue_age.arn]
  ok_actions    = [aws_sns_topic.queue_age.arn]
}
