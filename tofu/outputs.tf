output "report_link_base_url" {
  description = "API Gateway URL behind the stable report links posted to Slack"
  value       = aws_apigatewayv2_api.links.api_endpoint
}

output "lambda_function_name" {
  description = "Name of the Lambda function (for manual invoke / logs)"
  value       = aws_lambda_function.reporter.function_name
}

output "s3_bucket_name" {
  description = "Bucket holding tofu state, lambda zip, and markdown reports"
  value       = local.full_name
}

output "dynamodb_table_name" {
  description = "History + run-marker table"
  value       = aws_dynamodb_table.history.name
}

output "secrets_ssm_parameter" {
  description = <<-EOT
    Consolidated JSON secret + config bundle. Set with:
      aws ssm put-parameter --name <name> --type SecureString --overwrite \
        --value '{
          "slack_webhook_url": "https://hooks.slack.com/...",
          "litellm_api_key":   "sk-...",
          "litellm_base_url":  "https://litellm.example.com",
          "litellm_model":     "cheap",
          "report_link_key":   "<random 32+ bytes, e.g. openssl rand -hex 32>",
          "monthly_budgets_usd": {"111111111111": 5000, "222222222222": 1200}
        }'
  EOT
  value       = aws_ssm_parameter.secrets.name
}

output "schedule" {
  description = "Effective EventBridge schedule expression"
  value       = aws_cloudwatch_event_rule.daily.schedule_expression
}

output "cloudwatch_log_group" {
  description = "Tail with: aws logs tail <name> --follow"
  value       = aws_cloudwatch_log_group.lambda.name
}
