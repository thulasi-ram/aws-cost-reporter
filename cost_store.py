"""Costs already fetched, kept in the history table so they are paid for once.

Cost Explorer charges per request, and a report looks back 13 months of which
only the last few days are new. So, once settled, these are stored:

    pk="costs#day"          sk=YYYY-MM-DD  every account and service that day
    pk="costs#month"        sk=YYYY-MM     every account's usage that month
    pk="costs#commitments"  sk=YYYY-MM-DD  the Savings Plan and RI snapshot

A stored day or month is never fetched again; gaps after missed runs fill
themselves. Any storage problem means fetching from Cost Explorer as if nothing
were stored, never a failed report.
"""

import calendar
import json
import logging
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any

import polars as pl
from boto3.dynamodb.conditions import Key

from memory import TTL_DAYS, query_all

logger = logging.getLogger("cost_reporter.store")

DAY_PK = "costs#day"
MONTH_PK = "costs#month"
COMMITMENTS_PK = "costs#commitments"

# Daily usage was measured to reach its final value within 4 days.
SETTLE_DAYS = 5
# The snapshot takes one or two requests per account and covers 90 days, so a
# few days make little difference to it.
COMMITMENTS_MAX_AGE_DAYS = 7
ONE_DAY = timedelta(days=1)


class CostStore:
    """Without a table nothing is stored and everything is fetched.

    `refresh` ignores what is stored and replaces it.
    """

    def __init__(
        self, table: Any = None, writable: bool = True, refresh: bool = False,
        today: date | None = None,
    ) -> None:
        self._table = table
        self._writable = writable
        self._refresh = refresh
        self._today = today or datetime.now(timezone.utc).date()

    def _load(self, pk: str, first: str, last: str) -> dict[str, Any]:
        if self._table is None or self._refresh:
            return {}
        try:
            items = query_all(
                self._table,
                KeyConditionExpression=Key("pk").eq(pk) & Key("sk").between(first, last),
            )
            return {i["sk"]: json.loads(i["data"]) for i in items}
        except Exception:  # noqa: BLE001
            logger.exception("Could not read %s; fetching it instead", pk)
            return {}

    def _save(self, pk: str, data: dict[str, Any], expires: bool = True) -> None:
        if self._table is None or not self._writable or not data:
            return
        now = datetime.now(timezone.utc)
        extra = {"ingested_at": now.isoformat()}
        if expires:
            extra["expires_at"] = int((now + timedelta(days=TTL_DAYS)).timestamp())
        try:
            with self._table.batch_writer() as batch:
                for sk, value in data.items():
                    # A JSON string: DynamoDB refuses floats.
                    text = json.dumps(value, separators=(",", ":"))
                    batch.put_item(Item={"pk": pk, "sk": sk, "data": text, **extra})
            logger.info("Stored %d %s item(s)", len(data), pk)
        except Exception:  # noqa: BLE001
            logger.exception("Could not store %s; it will be fetched again", pk)

    def _settled(self, day: date) -> bool:
        return self._today >= day + timedelta(days=SETTLE_DAYS)

    def costs(
        self, start: date, end_exclusive: date,
        fetch: Callable[[date, date], pl.DataFrame],
    ) -> pl.DataFrame:
        """Daily costs, fetching from the first day that is not stored."""
        last = end_exclusive - ONE_DAY
        stored = self._load(DAY_PK, start.isoformat(), last.isoformat())
        first = start
        while first < end_exclusive and first.isoformat() in stored:
            first += ONE_DAY
        logger.info(
            "Costs: %d day(s) stored, %d to fetch",
            (first - start).days, (end_exclusive - first).days,
        )
        rows = [
            {"date": date.fromisoformat(sk), "account_id": a, "service": s, "cost": c}
            for sk, accounts in stored.items() if sk < first.isoformat()
            for a, services in accounts.items() for s, c in services.items()
        ]
        schema = {
            "date": pl.Date, "account_id": pl.Utf8, "service": pl.Utf8,
            "cost": pl.Float64,
        }
        df = pl.DataFrame(rows, schema=schema)
        if first < end_exclusive:
            fresh = fetch(first, end_exclusive).filter(pl.col("date") >= first)
            days: dict[str, dict[str, dict[str, float]]] = {}
            for r in fresh.iter_rows(named=True):
                if self._settled(r["date"]):
                    day = days.setdefault(r["date"].isoformat(), {})
                    day.setdefault(r["account_id"], {})[r["service"]] = round(r["cost"], 6)
            self._save(DAY_PK, days)
            df = pl.concat([df, fresh.select(list(schema))])
        return df.sort(["date", "account_id", "service"])

    def months(
        self, needed: list[date], usage: pl.DataFrame, usage_start: date,
        fetch: Callable[[date, date], list[dict]],
    ) -> dict[date, dict[str, float]]:
        """{first of month: {account: usage}} for the `needed` full months.

        Months that `usage` (daily, from `usage_start`) covers are summed from
        it; older ones come from the store or, once, from Cost Explorer.
        """
        stored = self._load(MONTH_PK, f"{min(needed):%Y-%m}", f"{max(needed):%Y-%m}")
        out: dict[date, dict[str, float]] = {}
        missing: list[date] = []
        for m in needed:
            if m >= usage_start:
                totals = (
                    usage.filter(pl.col("date").is_between(m, _month_end(m)))
                    .group_by("account_id").agg(pl.col("cost").sum())
                )
                out[m] = dict(totals.iter_rows())
            elif f"{m:%Y-%m}" in stored:
                out[m] = stored[f"{m:%Y-%m}"]
            else:
                missing.append(m)
        if missing:
            try:
                for r in fetch(min(missing), _month_end(max(missing)) + ONE_DAY):
                    if r["date"] in missing:
                        out.setdefault(r["date"], {})[r["account_id"]] = r["cost"]
            except Exception:  # noqa: BLE001
                logger.exception("No costs for %d older month(s)", len(missing))
        self._save(
            MONTH_PK,
            {
                f"{m:%Y-%m}": {a: round(c, 6) for a, c in totals.items()}
                for m, totals in out.items()
                if f"{m:%Y-%m}" not in stored and self._settled(_month_end(m))
            },
            expires=False,  # a dozen small items a year
        )
        return out

    def commitments(self, report_date: date) -> dict | None:
        """The latest snapshot no more than a week older than the report."""
        first = report_date - timedelta(days=COMMITMENTS_MAX_AGE_DAYS - 1)
        found = self._load(COMMITMENTS_PK, first.isoformat(), report_date.isoformat())
        return found[max(found)] if found else None

    def save_commitments(self, report_date: date, snapshot: dict) -> None:
        self._save(COMMITMENTS_PK, {report_date.isoformat(): snapshot})


def _month_end(first: date) -> date:
    return first.replace(day=calendar.monthrange(first.year, first.month)[1])
