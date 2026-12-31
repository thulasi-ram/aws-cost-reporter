"""The daily report run. Invoked through router.py, the Lambda entrypoint.

Procedural flow:
  1. Read config from environment (set by the Tofu-provisioned Lambda)
  2. Resolve the JSON secret bundle from SSM (Slack webhook + optional LiteLLM key)
  3. Run the shared pipeline from cost_reporter.py (CE -> polars -> HTML)
  4. Persist to DynamoDB: the report-day costs, plus what this report said
     (memory.py) so tomorrow's run can follow up instead of repeating it
  5. Upload the HTML report to S3 and mint a stable link to it (see
     link_handler.py; falls back to a presigned URL if links aren't set up)
  6. Post a Slack Block Kit message (rich tables, no images) via urllib
  7. Write the run marker to DynamoDB (audit trail of last successful run)
  8. On any failure, post a short Slack error and re-raise so the CloudWatch
     alarm fires.

Besides the daily run it takes two other events, which post nothing. One records
a fact, the other changes settings (cost_context.py):
    {"remember": {"service": "AWS Glue", "note": "Backfill until March",
                  "account_id": "...", "until": "2027-03-31",
                  "max_usd_per_day": 40}}
    {"configure": {"companies": {"<account id>": "Company A"},
                   "usd_inr": {"2026-12": 96.1}}}

The pipeline is safe to re-run for the same report day: every downstream
write (DynamoDB PutItem, S3 PutObject) overwrites, so re-invoking just
refreshes history and re-posts the same report to Slack. That is by
design — invocation means "notify", and idempotency belongs on the data
writes, not on the Slack post.

Required environment variables:
    S3_BUCKET           — bucket for the HTML report
    DYNAMODB_TABLE      — table for history + run markers
    SECRETS_SSM_PARAM   — SSM SecureString name holding a JSON object:
                            slack_webhook_url    (required)
                            litellm_api_key      (optional — enables AI Analysis)
                            litellm_base_url     (required for AI Analysis)
                            litellm_model        (optional — gateway alias,
                                                  default "cheap")
                            report_link_key      (optional — HMAC key for
                                                  stable report links)
                            monthly_budgets_usd  (optional — {account_id: usd}
                                                  monthly budget map; enables
                                                  burn-vs-budget analysis)
Optional:
    REPORT_LINK_BASE_URL   — API Gateway URL in front of router.py; with
                             report_link_key, Slack gets a link that never
                             expires
    PRESIGNED_URL_TTL_DAYS — fallback presigned URL TTL, default 7. NB: the
                             URL really dies when the Lambda's STS session
                             does (hours), whatever this says
    ENVIRONMENT            — label shown in the Slack title (default: prod)
"""

import json
import logging
import os
import shutil
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import boto3
import polars as pl

import cost_context
import memory
from alerts import Alert
from cost_context import CostContext
from cost_reporter import (
    LOOKBACK_DAYS,
    TOP_N_SLACK,
    AccountSummary,
    alert_title,
    build_account_summary,
    build_alerts,
    build_burn,
    build_cost_dataframe,
    fetch_account_map,
    load_commitments,
    maybe_generate_ai_analysis,
    mtd_usage,
    partial_day,
    resolve_report_day,
    short_service,
    write_report,
)
from cost_store import CostStore
from link_handler import report_key as _report_key
from link_handler import report_link

logger = logging.getLogger("cost_reporter.lambda")
logger.setLevel(logging.INFO)

# Clients created at module scope so they are reused across warm invocations.
_S3 = boto3.client("s3")
_DDB = boto3.resource("dynamodb")
_SSM = boto3.client("ssm")


# -----------------------------------------------------------------------------
# Config
# -----------------------------------------------------------------------------
def _env(name: str, default: str | None = None, required: bool = True) -> str:
    val = os.environ.get(name, default)
    if required and not val:
        raise RuntimeError(f"Missing required env var: {name}")
    return val  # type: ignore[return-value]


def _load_config() -> dict[str, Any]:
    return {
        "s3_bucket": _env("S3_BUCKET"),
        "ddb_table": _env("DYNAMODB_TABLE"),
        "ssm_param": _env("SECRETS_SSM_PARAM"),
        "ttl_days": int(_env("PRESIGNED_URL_TTL_DAYS", "7", required=False)),
        "link_base_url": _env("REPORT_LINK_BASE_URL", "", required=False),
        "environment": _env("ENVIRONMENT", "prod", required=False),
    }


def _load_secrets(ssm_param: str) -> dict[str, str]:
    """Fetch the JSON secret bundle from SSM and return it as a dict.

    Expected keys:
        slack_webhook_url  (required)
        litellm_api_key    (optional — enables AI Analysis)
    """
    resp = _SSM.get_parameter(Name=ssm_param, WithDecryption=True)
    raw = resp["Parameter"]["Value"]
    try:
        secrets = json.loads(raw)
    except json.JSONDecodeError as e:
        raise RuntimeError(
            f"SSM parameter {ssm_param} is not valid JSON: {e}"
        ) from e
    if not isinstance(secrets, dict):
        raise RuntimeError(f"SSM parameter {ssm_param} must be a JSON object")
    if not secrets.get("slack_webhook_url"):
        raise RuntimeError(
            f"SSM parameter {ssm_param} missing required key 'slack_webhook_url'"
        )
    return secrets


# -----------------------------------------------------------------------------
# DynamoDB: run markers + history persistence
# -----------------------------------------------------------------------------
def _mark_run(table_name: str, report_date: date, report_url: str) -> None:
    table = _DDB.Table(table_name)
    ttl = int((datetime.now(timezone.utc) + timedelta(days=400)).timestamp())
    table.put_item(
        Item={
            "pk": "run",
            "sk": report_date.isoformat(),
            "status": "success",
            "report_url": report_url,
            "ingested_at": datetime.now(timezone.utc).isoformat(),
            "expires_at": ttl,
        }
    )


def _persist_history(table_name: str, df: pl.DataFrame, report_date: date) -> None:
    """Write the report-day slice to DynamoDB.

    Idempotent — PutItem overwrites on re-runs. Over time this accumulates a
    longer history than CE retains cheaply, which is what unlocks the Phase 2+
    long-range trend work.
    """
    slice_df = df.filter(pl.col("date") == report_date)
    if slice_df.is_empty():
        logger.info("No rows to persist for %s", report_date)
        return

    table = _DDB.Table(table_name)
    ttl = int((datetime.now(timezone.utc) + timedelta(days=400)).timestamp())
    ingested_at = datetime.now(timezone.utc).isoformat()
    written = 0
    with table.batch_writer() as batch:
        for row in slice_df.iter_rows(named=True):
            batch.put_item(
                Item={
                    "pk": row["account_id"],
                    "sk": f"{row['date'].isoformat()}#{row['service']}",
                    "date": row["date"].isoformat(),
                    "service": row["service"],
                    "cost": Decimal(f"{row['cost']:.6f}"),
                    "ingested_at": ingested_at,
                    "expires_at": ttl,
                }
            )
            written += 1
    logger.info("Persisted %d history rows to %s", written, table_name)


# -----------------------------------------------------------------------------
# S3: upload + presign
# -----------------------------------------------------------------------------
def _upload_artifact(
    bucket: str, key: str, path: Path, content_type: str
) -> None:
    _S3.upload_file(
        str(path),
        bucket,
        key,
        ExtraArgs={
            "ContentType": content_type,
            "ServerSideEncryption": "AES256",
        },
    )


def _presign(bucket: str, key: str, ttl_seconds: int) -> str:
    return _S3.generate_presigned_url(
        "get_object",
        Params={"Bucket": bucket, "Key": key},
        ExpiresIn=ttl_seconds,
    )


# -----------------------------------------------------------------------------
# Slack formatting + POST
# -----------------------------------------------------------------------------
# Slack hard limits: 2900 chars/section, 50 blocks/message.
_SECTION_LIMIT = 2900
_MAX_BLOCKS = 50
DIVIDER = {"type": "divider"}


def _mrkdwn(text: str) -> dict:
    return {"type": "mrkdwn", "text": text}


def _section(text: str) -> dict:
    return {"type": "section", "text": _mrkdwn(text[:_SECTION_LIMIT])}


def _usd(x: float) -> str:
    """Whole dollars once cents stop mattering."""
    return f"${x:,.0f}" if x >= 9.995 else f"${x:,.2f}"


def _inr(x: float) -> str:
    if x >= 1e7:
        return f"₹{x / 1e7:.2f} Cr"
    return f"₹{x / 1e5:.1f}L" if x >= 1e5 else f"₹{x:,.0f}"


def _versus(day: float, ref: float) -> str:
    """"↑12% vs $870", or just the figure when the move is under 10% or $1."""
    if ref <= 0 or abs(day - ref) < 1 or abs(day - ref) / ref < 0.1:
        return f"about the same as {_usd(ref)}"
    arrow = "↑" if day > ref else "↓"
    return f"{arrow}{abs(day - ref) / ref * 100:.0f}% vs {_usd(ref)}"


# Fixed-width per-account table: 24 + 4 x (1 + 9) = 64 columns, which fits
# Slack's code block without wrapping.
_COL_SERVICE = 24
_COL_USD = 9


def _truncate(s: str, width: int) -> str:
    return s if len(s) <= width else s[: width - 1] + "…"


def _table_row(name: str, *figures: str) -> str:
    return f"{_truncate(name, _COL_SERVICE):<{_COL_SERVICE}}" + "".join(
        f" {f:>{_COL_USD}}" for f in figures
    )


def _account_table(s: AccountSummary) -> str:
    week_ago = s.report_date - timedelta(days=7)
    header = _table_row(
        "Service", f"{s.report_date:%b %d}", f"{week_ago:%b %d}", "7d avg", "30d avg"
    )
    rows = [header, "─" * len(header)]
    for row in s.services.head(TOP_N_SLACK).iter_rows(named=True):
        rows.append(_table_row(
            short_service(row["service"]),
            *(_usd(row[c]) for c in ("day", "week_ago", "avg_7d", "avg_30d")),
        ))
    rows.append("·" * len(header))
    rows.append(_table_row(
        "TOTAL",
        *(_usd(v) for v in (
            s.total_day, s.total_week_ago, s.total_avg_7d, s.total_avg_30d
        )),
    ))
    return "\n".join(rows)


_ALERT_LABEL = {
    "new": ":red_circle: *New*",
    "early": ":large_orange_circle: *Early sign*",
    "ongoing": ":large_yellow_circle: Ongoing",
    "resolved": ":large_green_circle: Resolved",
}


def _alert_line(a: Alert, account_name: str) -> str:
    text = f"{_ALERT_LABEL[a.kind]}  {alert_title(a)}, {account_name}: "
    if a.kind == "resolved":
        return text + f"{_usd(a.now)} a day after {_usd(a.peak)}"
    if a.kind == "early":
        return text + (
            f"already {_usd(a.now)} on {a.since:%b %d}"
            + (f", usually {_usd(a.was)}" if a.was >= 0.01 else "")
        )
    text += f"{_usd(a.now)} a day"
    if a.was >= 0.01:
        text += f", was {_usd(a.was)}"
    return text + (f", since {a.since:%b %d}" if a.kind == "ongoing" else "")


def _alerts_text(alerts: list[Alert], names: dict[str, str]) -> str:
    """As many whole lines as fit in one Slack section."""
    lines = [
        _alert_line(a, names[a.account_id]) for a in alerts if a.kind != "expected"
    ]
    if not lines:
        return "*What changed* (pre-tax)\nNothing new today."
    out = "*What changed* (pre-tax)"
    for n, line in enumerate(lines):
        if len(out) + len(line) > _SECTION_LIMIT - 60:
            return out + f"\n…and {len(lines) - n} more in the full report"
        out += "\n" + line
    return out


def _rich_preformatted(text: str) -> dict:
    """Monospace block — Slack renders rich_text_preformatted as a code block."""
    return {
        "type": "rich_text",
        "elements": [
            {
                "type": "rich_text_preformatted",
                "elements": [{"type": "text", "text": text}],
            }
        ],
    }


def _slack_payload(
    summaries: list[AccountSummary],
    alerts: list[Alert],
    month: dict,
    context: CostContext,
    report_date: date,
    report_url: str,
    environment: str,
) -> dict:
    """Block Kit message: totals, month, what changed, a table per account."""
    title = f"AWS Cost Report — {report_date} (UTC)"
    if environment and environment != "prod":
        title += f" [{environment}]"

    day = sum(s.total_day for s in summaries)
    fx_rate, fx_month = context.fx(report_date)

    def month_field(label: str, value: float) -> dict:
        with_gst = value * (1 + context.gst_rate)
        return _mrkdwn(
            f"*{label}*\n{_usd(value)} · {_inr(value * fx_rate)} pre-tax\n"
            f"_{_usd(with_gst)} · {_inr(with_gst * fx_rate)} with GST_"
        )

    blocks: list[dict] = [
        {"type": "header", "text": {"type": "plain_text", "text": title}},
        {
            "type": "section",
            "fields": [
                _mrkdwn(
                    f"*{report_date:%a, %b %d}, pre-tax*\n{_usd(day)}\n"
                    f"_{_versus(day, sum(s.total_week_ago for s in summaries))} last week_"
                ),
                _mrkdwn(
                    f"*7-day average, pre-tax*\n{_usd(sum(s.total_avg_7d for s in summaries))}\n"
                    f"_30d {_usd(sum(s.total_avg_30d for s in summaries))}, "
                    f"90d {_usd(sum(s.total_avg_90d for s in summaries))}_"
                ),
                month_field(f"{report_date:%B} so far", month["mtd"]),
                month_field(f"{report_date:%B} estimate", month["estimate"]),
            ],
        },
        {
            "type": "context",
            "elements": [_mrkdwn(
                f"_{partial_day(report_date):%b %d} so far: "
                f"{_usd(sum(s.total_partial for s in summaries))}, still filling in. "
                f"Daily costs, here and in the tables, are pre-tax without Support. "
                f"Month figures include Support at {context.support_rate:.1%} of "
                f"usage, ₹{fx_rate:.2f} per dollar ({fx_month})._"
            )],
        },
        DIVIDER,
        _section(_alerts_text(alerts, {s.account_id: s.account_name for s in summaries})),
        DIVIDER,
    ]

    # --- Per-account table ---
    for s in summaries:
        blocks.append(
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": f"{s.account_name} ({s.account_id})",
                },
            }
        )
        blocks.append(_rich_preformatted(_account_table(s)))

    blocks.append(
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Open full report"},
                    "url": report_url,
                    "style": "primary",
                }
            ],
        }
    )

    return {"blocks": blocks[:_MAX_BLOCKS]}


def _post_slack(webhook_url: str, payload: dict) -> None:
    """POST a Block Kit payload to a Slack incoming webhook.

    urllib raises HTTPError for non-2xx, so the previous `resp.status >= 300`
    check was unreachable. Catch HTTPError explicitly and include Slack's
    response body in the log so invalid-blocks / no-such-channel surface
    loudly instead of silently.
    """
    host = webhook_url.split("/")[2] if "://" in webhook_url else webhook_url
    data = json.dumps(payload).encode("utf-8")
    logger.info("Posting Slack payload (%d bytes, %d blocks) to %s",
                len(data), len(payload.get("blocks", [])), host)
    req = urllib.request.Request(
        webhook_url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            logger.info("Slack responded %d: %s", resp.status, body[:200])
            # Slack webhooks return "ok" on success. Anything else is a warning
            # (e.g. "invalid_blocks") returned as a 200 — surface it.
            if body.strip() != "ok":
                raise RuntimeError(f"Slack webhook non-ok response: {body!r}")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"Slack webhook HTTP {e.code}: {body!r}"
        ) from e


def _post_slack_error(webhook_url: str, err: Exception, report_date: date) -> None:
    """Best-effort error notification. Swallows its own failures."""
    try:
        payload = {
            "blocks": [
                {
                    "type": "header",
                    "text": {
                        "type": "plain_text",
                        "text": f"AWS cost report failed ({report_date})",
                    },
                },
                _section(f"```{type(err).__name__}: {err}```"),
            ]
        }
        _post_slack(webhook_url, payload)
    except Exception:  # noqa: BLE001
        logger.exception("Failed to post error notification to Slack")


# -----------------------------------------------------------------------------
# Handler
# -----------------------------------------------------------------------------
def _recall(table: Any, report_date: date) -> dict:
    """Earlier reports and facts. A report without memory beats no report."""
    try:
        return memory.recall(table, report_date)
    except Exception:  # noqa: BLE001
        logger.exception("Could not read memory; continuing without it")
        return memory.EMPTY


def handler(event: dict, context: object) -> dict:
    cfg = _load_config()
    table = _DDB.Table(cfg["ddb_table"])
    if isinstance(event, dict) and "remember" in event:
        return {"status": "remembered", **memory.remember(table, event["remember"])}
    if isinstance(event, dict) and "configure" in event:
        return {"status": "configured", **cost_context.configure(table, event["configure"])}

    secrets = _load_secrets(cfg["ssm_param"])
    webhook_url = secrets["slack_webhook_url"]

    # Expose LiteLLM config (when present) via env so cost_reporter's AI helper
    # picks it up without needing a parameter-passing detour. Keeping a single
    # source of config in the SSM bundle — no duplicate Lambda env vars.
    for secret_key, env_key in (
        ("litellm_api_key", "LITELLM_API_KEY"),
        ("litellm_base_url", "LITELLM_BASE_URL"),
        ("litellm_model", "LITELLM_MODEL"),
    ):
        value = str(secrets.get(secret_key) or "").strip()
        if value:
            os.environ[env_key] = value

    # Per-account monthly budgets (USD). Optional. Coerce numeric values and
    # drop anything malformed rather than failing the run.
    raw_budgets = secrets.get("monthly_budgets_usd") or {}
    budgets: dict[str, float] = {}
    if isinstance(raw_budgets, dict):
        for acct_id, val in raw_budgets.items():
            try:
                budgets[str(acct_id)] = float(val)
            except (TypeError, ValueError):
                logger.warning(
                    "Skipping non-numeric budget for account %s in SSM bundle",
                    acct_id,
                )

    # Allow an event-level date override for ad-hoc re-runs via aws lambda invoke
    date_override = event.get("date") if isinstance(event, dict) else None
    report_date = resolve_report_day(date_override)

    try:
        # Lambda's only writable location is /tmp. Wipe per-invocation so warm
        # containers don't leak artifacts between runs.
        out_dir = Path("/tmp/report")
        shutil.rmtree(out_dir, ignore_errors=True)
        out_dir.mkdir(parents=True, exist_ok=True)

        # --- Shared pipeline (same functions the CLI uses) ---
        start = report_date - timedelta(days=LOOKBACK_DAYS - 1)
        # Fetch through the partial day too; it's split out in the summaries.
        end_exclusive = partial_day(report_date) + timedelta(days=1)
        logger.info(
            "Generating report for %s (window %s -> %s inclusive, %s partial)",
            report_date,
            start,
            report_date,
            partial_day(report_date),
        )

        accounts = fetch_account_map()
        store = CostStore(
            table, refresh=isinstance(event, dict) and bool(event.get("refresh"))
        )
        df = store.costs(start, end_exclusive, build_cost_dataframe)

        cost_ctx = cost_context.load(table)
        recalled = _recall(table, report_date)

        summaries = [
            build_account_summary(df, acct_id, accounts[acct_id], report_date)
            for acct_id in sorted(accounts)
        ]
        alerts = build_alerts(df, accounts, report_date, recalled)

        summaries.sort(key=lambda s: s.total_day, reverse=True)
        burn_figures = build_burn(df, summaries, report_date, cost_ctx, store)
        commitments = load_commitments(report_date, accounts, store)
        ai_analysis, ai_enabled = maybe_generate_ai_analysis(
            summaries, alerts, commitments, df, report_date, cost_ctx, recalled,
            burn_figures,
            budgets=budgets or None,
        )
        report_path = write_report(
            summaries,
            alerts,
            report_date,
            out_dir,
            df,
            cost_ctx,
            burn_figures,
            commitments=commitments,
            ai_analysis=ai_analysis,
            ai_enabled=ai_enabled,
        )

        # --- Persist raw data to DynamoDB (unfiltered: includes lump services) ---
        # Only the fully-billed report day; the partial day lands tomorrow
        # (and overwrites any partial rows older runs wrote for it).
        _persist_history(cfg["ddb_table"], df, report_date)

        # --- Remember what this report said, for the next one ---
        month = cost_ctx.month_figures(
            mtd_usage(df, list(accounts), report_date),
            sum(s.total_avg_7d for s in summaries),
            report_date,
        )
        memory.save_report(
            table,
            report_date,
            [a.to_dict() for a in alerts],
            {
                "day": round(sum(s.total_day for s in summaries), 2),
                "month_to_date": round(month["mtd"], 2),
                "month_estimate": round(month["estimate"], 2),
            },
            ai_analysis,
        )

        # --- Upload HTML report to S3 and presign ---
        report_key = _report_key(report_date.isoformat())
        _upload_artifact(cfg["s3_bucket"], report_key, report_path, "text/html")
        link_key = str(secrets.get("report_link_key") or "").strip()
        if cfg["link_base_url"] and link_key:
            report_url = report_link(
                cfg["link_base_url"], link_key, report_date.isoformat()
            )
        else:
            logger.warning(
                "Stable report links not configured (REPORT_LINK_BASE_URL / "
                "report_link_key) — falling back to a presigned URL that "
                "expires with this Lambda's session"
            )
            ttl_seconds = cfg["ttl_days"] * 24 * 3600
            report_url = _presign(cfg["s3_bucket"], report_key, ttl_seconds)

        # --- Post to Slack ---
        payload = _slack_payload(
            summaries, alerts, month, cost_ctx, report_date, report_url,
            cfg["environment"],
        )
        _post_slack(webhook_url, payload)

        # --- Audit marker (updates report_url on every successful run) ---
        _mark_run(cfg["ddb_table"], report_date, report_url)

        logger.info("Report posted successfully for %s", report_date)
        return {
            "status": "success",
            "report_date": report_date.isoformat(),
            "report_url": report_url,
            "accounts": len(summaries),
        }

    except Exception as err:  # noqa: BLE001
        logger.exception("Report generation failed")
        _post_slack_error(webhook_url, err, report_date)
        raise
