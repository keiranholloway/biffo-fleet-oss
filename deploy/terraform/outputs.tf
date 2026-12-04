output "webhook_url" {
  description = "URL to set as the GitHub App's webhook URL."
  value       = aws_apigatewayv2_api.webhook.api_endpoint
}

output "queue_url" {
  description = "SQS queue URL the consumer long-polls."
  value       = aws_sqs_queue.events.url
}

output "consumer_policy_arn" {
  description = "ARN of the least-privilege consumer IAM policy."
  value       = aws_iam_policy.consumer.arn
}

output "forwarder_function_name" {
  value = aws_lambda_function.forwarder.function_name
}
