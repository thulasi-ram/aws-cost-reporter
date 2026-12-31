# ---------------------------------------------------------------------------
# Stable report links: GET /r/{date} redirects to a fresh presigned URL.
#
# Presigned URLs die with the credentials that signed them, and the reporter
# signs with its role's temporary STS session (hours), so Slack links used to
# expire the same day. Links are re-signed on every click instead; see
# link_handler.py.
#
# The reporter Lambda serves these too (router.py sends web requests to the
# link handler and nothing else). API Gateway, rather than a Function URL,
# because a public Function URL needs lambda:InvokeFunction granted to
# everyone, which would let outsiders trigger reports. Here only this API can
# invoke the function, and it has only this one route.
# ---------------------------------------------------------------------------
resource "aws_apigatewayv2_api" "links" {
  name          = "${local.full_name}-links"
  protocol_type = "HTTP"
}

resource "aws_apigatewayv2_integration" "links" {
  api_id                 = aws_apigatewayv2_api.links.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.reporter.invoke_arn
  payload_format_version = "2.0"
}

# Public by design: the HMAC token in each link is the access control.
resource "aws_apigatewayv2_route" "report" {
  api_id    = aws_apigatewayv2_api.links.id
  route_key = "GET /r/{date}"
  target    = "integrations/${aws_apigatewayv2_integration.links.id}"
}

resource "aws_apigatewayv2_stage" "links" {
  api_id      = aws_apigatewayv2_api.links.id
  name        = "$default"
  auto_deploy = true

  # A handful of clicks a day; this caps what a scanner could cost.
  default_route_settings {
    throttling_rate_limit  = 5
    throttling_burst_limit = 10
  }
}

resource "aws_lambda_permission" "links" {
  statement_id  = "AllowReportLinks"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.reporter.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.links.execution_arn}/*/*"
}
