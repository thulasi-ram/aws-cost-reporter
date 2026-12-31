"""What earlier runs said, and what people told us. Kept in the history table.

    pk="memory#report"  sk=YYYY-MM-DD         alerts, headline figures, AI text
    pk="memory#fact"    sk=account_id#service  a note that mutes an alert

Reads for a report only look at days BEFORE it, so re-running or backfilling a
day never sees its own output and gives the same answer every time.
"""

import html
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from boto3.dynamodb.conditions import Key

logger = logging.getLogger("cost_reporter.memory")

REPORT_PK = "memory#report"
FACT_PK = "memory#fact"
RECALL_DAYS = 7
TTL_DAYS = 400
MAX_ANALYSIS_CHARS = 60_000     # DynamoDB items are capped at 400 KB
MAX_RECALLED_CHARS = 6_000      # previous day's analysis, as given to the AI


def query_all(table: Any, **kwargs: Any) -> list[dict]:
    items: list[dict] = []
    while True:
        resp = table.query(**kwargs)
        items += resp["Items"]
        if "LastEvaluatedKey" not in resp:
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def recall(table: Any, report_date: date) -> dict:
    """{"reports": newest first, "facts": active on report_date}."""
    first = report_date - timedelta(days=RECALL_DAYS)
    last = report_date - timedelta(days=1)
    reports = query_all(
        table,
        KeyConditionExpression=Key("pk").eq(REPORT_PK)
        & Key("sk").between(first.isoformat(), last.isoformat()),
        ScanIndexForward=False,
    )
    day = report_date.isoformat()
    facts = [
        {
            "account_id": f["account_id"],
            "service": f["service"],
            "note": f["note"],
            "until": f.get("until"),
            "max_usd_per_day": (
                float(f["max_usd_per_day"]) if "max_usd_per_day" in f else None
            ),
        }
        for f in query_all(table, KeyConditionExpression=Key("pk").eq(FACT_PK))
        if not f.get("until") or f["until"] >= day
    ]
    return {
        "reports": [
            {
                "date": r["sk"],
                "alerts": json.loads(r["alerts"]),
                "figures": json.loads(r["figures"]),
                "analysis": r.get("analysis", ""),
            }
            for r in reports
        ],
        "facts": facts,
    }


def warned_early(memory: dict, report_date: date) -> set[tuple[str, str]]:
    """Early warnings the previous day's report raised about this report day."""
    day = report_date.isoformat()
    return {
        (a["account_id"], a["service"])
        for r in memory["reports"]
        for a in r["alerts"]
        if a["kind"] == "early" and a["since"] == day
    }


def save_report(
    table: Any,
    report_date: date,
    alerts: list[dict],
    figures: dict,
    analysis: str | None,
) -> None:
    now = datetime.now(timezone.utc)
    table.put_item(Item={
        "pk": REPORT_PK,
        "sk": report_date.isoformat(),
        # JSON strings: DynamoDB refuses floats, and nothing queries inside.
        "alerts": json.dumps(alerts),
        "figures": json.dumps(figures),
        "analysis": (analysis or "")[:MAX_ANALYSIS_CHARS],
        "ingested_at": now.isoformat(),
        "expires_at": int((now + timedelta(days=TTL_DAYS)).timestamp()),
    })


def remember(table: Any, fact: dict) -> dict:
    """Store a fact. Saving the same account and service again replaces it.

    Required: service, note. Optional: account_id (default every account),
    until (YYYY-MM-DD), max_usd_per_day (alert again above this). To forget a
    fact, save it with an `until` in the past.
    """
    service, note = str(fact.get("service") or ""), str(fact.get("note") or "")
    if not service or not note:
        raise ValueError("a fact needs both 'service' and 'note'")
    account_id = str(fact.get("account_id") or "*")
    item: dict[str, Any] = {
        "pk": FACT_PK,
        "sk": f"{account_id}#{service}",
        "account_id": account_id,
        "service": service,
        "note": note,
        "ingested_at": datetime.now(timezone.utc).isoformat(),
    }
    if fact.get("until"):
        item["until"] = date.fromisoformat(str(fact["until"])).isoformat()
    if fact.get("max_usd_per_day") is not None:
        item["max_usd_per_day"] = Decimal(str(float(fact["max_usd_per_day"])))
    table.put_item(Item=item)
    return {k: item[k] for k in ("account_id", "service", "note")}


def _text(fragment: str) -> str:
    """Analysis HTML as plain text, one line per block."""
    text = re.sub(r"</(p|li|h3|h4)>", "\n", fragment)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def for_ai(memory: dict) -> dict:
    """The last analysis in full, older ones as their opening paragraph."""
    previous = []
    for n, r in enumerate(memory["reports"]):
        text = _text(r["analysis"])
        previous.append({
            "date": r["date"],
            "figures": r["figures"],
            "analysis": text[:MAX_RECALLED_CHARS] if n == 0 else text.split("\n")[0],
        })
    return {"previous_reports": previous, "facts": memory["facts"]}


EMPTY: dict = {"reports": [], "facts": []}
