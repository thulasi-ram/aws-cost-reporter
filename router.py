"""Lambda entrypoint. One function, two callers.

    API Gateway  GET /r/{date}  -> link_handler (redirect to the report)
    EventBridge / manual invoke -> lambda_handler (build and post the report)

API Gateway builds `requestContext.http` itself and nothing in a web request
can remove it, so a web request can only ever reach the link handler. The
report pipeline is imported on demand: it pulls in polars, which a redirect
should not wait for.
"""

import link_handler


def handler(event: dict, context: object) -> dict:
    if isinstance(event, dict) and "http" in (event.get("requestContext") or {}):
        return link_handler.handler(event, context)

    import lambda_handler

    return lambda_handler.handler(event, context)
