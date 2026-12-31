# ---------------------------------------------------------------------------
# DynamoDB, one table:
#   pk=account_id       sk=date#service        daily cost history
#   pk="run"            sk=date                run markers
#   pk="costs#day|month|commitments"           costs already fetched (cost_store.py)
#   pk="memory#report"  sk=date                what each report said
#   pk="memory#fact"    sk=account_id#service  things people told us
# ---------------------------------------------------------------------------
resource "aws_dynamodb_table" "history" {
  name         = "${local.full_name}-history"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"
  range_key    = "sk"

  attribute {
    name = "pk"
    type = "S"
  }

  attribute {
    name = "sk"
    type = "S"
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }

  point_in_time_recovery {
    enabled = true
  }
}

# ---------------------------------------------------------------------------
# SSM SecureString — consolidated JSON secret bundle for this app.
# One parameter holds every secret the Lambda needs (Slack webhook,
# LiteLLM virtual key, etc.) so we can add new keys without provisioning new
# resources or expanding IAM.
#
# Expected JSON shape:
#   {
#     "slack_webhook_url":   "https://hooks.slack.com/services/...",
#     "litellm_api_key":     "sk-...",           // optional — enables AI Analysis
#     "litellm_base_url":    "https://litellm.treebo.cc", // optional — default shown
#     "litellm_model":       "cheap",            // optional — gateway alias, default shown
#     "report_link_key":     "<openssl rand -hex 32>", // optional — enables stable report links
#     "monthly_budgets_usd": {                   // optional — per-account budget map
#       "111111111111": 5000,
#       "222222222222": 1200
#     }
#   }
#
# Tofu creates the parameter shell with a placeholder. Set the real value
# out-of-band (so it never lives in state files / Tofu plans):
#   aws ssm put-parameter --name <name> \
#       --value '{"slack_webhook_url":"...","litellm_api_key":"sk-..."}' \
#       --type SecureString --overwrite
# The `ignore_changes` below keeps Tofu from clobbering it on apply.
# ---------------------------------------------------------------------------
resource "aws_ssm_parameter" "secrets" {
  name = "/${local.full_name}/secrets"
  # Description left as originally deployed: changing it makes the provider
  # call PutParameter, which we never want touching the live secret value.
  description = "JSON secret bundle (slack_webhook_url, gemini_api_key, ...). Set via AWS CLI after apply."
  type        = "SecureString"
  value = jsonencode({
    slack_webhook_url   = "PLACEHOLDER"
    litellm_api_key     = ""
    litellm_base_url    = "https://litellm.treebo.cc"
    litellm_model       = "cheap"
    monthly_budgets_usd = {}
  })

  lifecycle {
    ignore_changes = [value]
  }
}
