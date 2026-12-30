locals {
  queue_name    = "${var.name_prefix}-events"
  function_name = "${var.name_prefix}-webhook-forwarder"
}

resource "aws_sqs_queue" "events" {
  name                      = local.queue_name
  message_retention_seconds = var.message_retention_seconds
  receive_wait_time_seconds = 20
  # The poller assumes 1200 s (consumer/event_source.py VISIBILITY_TIMEOUT); the AWS default is 30 s.
  visibility_timeout_seconds = 1200
}

# Packaged from webhook/: the forwarder and its dependency-free edge rules, side by side.
data "archive_file" "forwarder" {
  type        = "zip"
  output_path = "${path.module}/.build/forwarder.zip"

  source {
    content  = file("${path.module}/../../webhook/forward.py")
    filename = "forward.py"
  }

  source {
    content  = file("${path.module}/../../webhook/rules.py")
    filename = "rules.py"
  }
}

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "forwarder" {
  name               = "${var.name_prefix}-webhook-forwarder"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "forwarder" {
  statement {
    sid       = "SendToQueue"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.events.arn]
  }

  statement {
    sid     = "WriteLogs"
    actions = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = [
      aws_cloudwatch_log_group.forwarder.arn,
      "${aws_cloudwatch_log_group.forwarder.arn}:*",
    ]
  }
}

resource "aws_iam_role_policy" "forwarder" {
  name   = "send-and-log"
  role   = aws_iam_role.forwarder.id
  policy = data.aws_iam_policy_document.forwarder.json
}

resource "aws_cloudwatch_log_group" "forwarder" {
  name              = "/aws/lambda/${local.function_name}"
  retention_in_days = 30
}

resource "aws_lambda_function" "forwarder" {
  function_name    = local.function_name
  role             = aws_iam_role.forwarder.arn
  runtime          = "python3.13"
  handler          = "forward.handler"
  filename         = data.archive_file.forwarder.output_path
  source_code_hash = data.archive_file.forwarder.output_base64sha256
  timeout          = 10

  environment {
    variables = {
      QUEUE_URL        = aws_sqs_queue.events.url
      ENABLED_REPOS    = join(",", var.enabled_repos)
      FLEET_BOT_LOGINS = join(",", var.bot_logins)
      INTAKE_LABEL     = var.intake_label
    }
  }

  depends_on = [aws_cloudwatch_log_group.forwarder]
}

resource "aws_apigatewayv2_api" "webhook" {
  name          = "${var.name_prefix}-webhook"
  protocol_type = "HTTP"
}

resource "aws_apigatewayv2_integration" "forwarder" {
  api_id                 = aws_apigatewayv2_api.webhook.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.forwarder.invoke_arn
  payload_format_version = "2.0"
}

resource "aws_apigatewayv2_route" "webhook" {
  api_id    = aws_apigatewayv2_api.webhook.id
  route_key = "POST /"
  target    = "integrations/${aws_apigatewayv2_integration.forwarder.id}"
}

resource "aws_apigatewayv2_stage" "default" {
  api_id      = aws_apigatewayv2_api.webhook.id
  name        = "$default"
  auto_deploy = true
}

# create-api --target does not grant this; without it every request 500s.
resource "aws_lambda_permission" "apigw" {
  statement_id  = "AllowApiGatewayInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.forwarder.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.webhook.execution_arn}/*/*"
}

# Least-privilege policy for the workstation consumer. Attach it to the consumer's own
# identity out of band; this module creates no user, key or attachment.
data "aws_iam_policy_document" "consumer" {
  statement {
    sid       = "ConsumeQueue"
    actions   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueAttributes"]
    resources = [aws_sqs_queue.events.arn]
  }

  statement {
    sid       = "EdgeDeploy"
    actions   = ["lambda:UpdateFunctionCode", "lambda:GetFunction"]
    resources = [aws_lambda_function.forwarder.arn]
  }

  statement {
    sid       = "ReadLogs"
    actions   = ["logs:FilterLogEvents", "logs:GetLogEvents", "logs:DescribeLogStreams"]
    resources = ["${aws_cloudwatch_log_group.forwarder.arn}:*"]
  }

  statement {
    sid       = "DescribeLogGroups"
    actions   = ["logs:DescribeLogGroups"]
    resources = ["*"]
  }

  dynamic "statement" {
    for_each = var.dashboard_bucket == "" ? [] : [var.dashboard_bucket]

    content {
      sid     = "PublishStatus"
      actions = ["s3:PutObject"]
      resources = [
        "arn:aws:s3:::${statement.value}/fleet-status.json",
        "arn:aws:s3:::${statement.value}/fleet-metrics.json",
      ]
    }
  }
}

resource "aws_iam_policy" "consumer" {
  name   = "${var.name_prefix}-consumer"
  policy = data.aws_iam_policy_document.consumer.json
}
