"""Exchange rate, tax, Support rate and which company owns each account.

Kept in the history table, one item per setting and with no expiry, and changed
with a `configure` event (see lambda_handler.py):

    pk="config"  sk="company#<account id>"   the owning company's name
                 sk="usd_inr#YYYY-MM"        that month's average rate
                 sk="gst_rate", "support_rate"

With nothing stored the report runs on the defaults below, accounts ungrouped.
"""

import calendar
import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from boto3.dynamodb.conditions import Key

import memory

logger = logging.getLogger("cost_reporter.context")

PK = "config"
FRACTIONS = ("gst_rate", "support_rate")


@dataclass(frozen=True)
class CostContext:
    # Month -> average USD/INR. A month not listed uses the latest earlier one.
    usd_inr: dict[str, float] = field(default_factory=lambda: {"2026-08": 95.35})
    # AWS India invoices: GST on usage and Support alike.
    gst_rate: float = 0.18
    # AWS Support bills as a share of the month's usage and is posted bit by
    # bit against the 1st, so mid-month the posted figure always reads low.
    support_rate: float = 0.026
    # Account ID -> company name.
    companies: dict[str, str] = field(default_factory=dict)

    def fx(self, day: date) -> tuple[float, str]:
        """(rate, month it is from) for the month containing `day`."""
        month = day.strftime("%Y-%m")
        earlier = [m for m in self.usd_inr if m <= month]
        used = max(earlier) if earlier else min(self.usd_inr)
        return self.usd_inr[used], used

    def month_figures(self, usage: float, daily_avg: float, day: date) -> dict:
        """Pre-tax month to date and month estimate, Support included.

        Estimate: spend so far, plus the remaining days at the 7-day average.
        """
        remaining = calendar.monthrange(day.year, day.month)[1] - day.day
        with_support = 1 + self.support_rate
        return {
            "mtd": usage * with_support,
            "estimate": (usage + daily_avg * remaining) * with_support,
        }


def load(table: Any) -> CostContext:
    """Never fails the run: anything missing or unreadable means the default."""
    try:
        items = {
            i["sk"]: i["value"]
            for i in memory.query_all(table, KeyConditionExpression=Key("pk").eq(PK))
        }
        rates = {
            k.removeprefix("usd_inr#"): float(v)
            for k, v in items.items() if k.startswith("usd_inr#")
        }
        given: dict[str, Any] = {k: float(items[k]) for k in FRACTIONS if k in items}
        if rates:
            given["usd_inr"] = rates
        return CostContext(
            companies={
                k.removeprefix("company#"): v
                for k, v in items.items() if k.startswith("company#") and v
            },
            **given,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("Settings unusable (%s); using built-in defaults", e)
        return CostContext()


def configure(table: Any, changes: dict) -> dict:
    """Save the settings given and leave the rest alone. Returns all of them.

    {"companies": {account_id: name}, "usd_inr": {"YYYY-MM": rate},
     "gst_rate": 0.18, "support_rate": 0.026}
    An empty company name ungroups the account. Nothing is saved if any
    part is wrong.
    """
    unknown = set(changes) - {"companies", "usd_inr", *FRACTIONS}
    if unknown or not changes:
        raise ValueError(f"unknown or no settings: {sorted(unknown)}")
    values: dict[str, Any] = {}
    for account_id, company in (changes.get("companies") or {}).items():
        if not re.fullmatch(r"\d{12}", account_id) or not isinstance(company, str):
            raise ValueError("companies maps 12-digit account IDs to names")
        values[f"company#{account_id}"] = company.strip()
    for month, rate in (changes.get("usd_inr") or {}).items():
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month) or not float(rate) > 0:
            raise ValueError("usd_inr maps YYYY-MM to a positive rate")
        values[f"usd_inr#{month}"] = Decimal(str(float(rate)))
    for name in FRACTIONS:
        if name in changes:
            if not 0 <= float(changes[name]) < 1:
                raise ValueError(f"{name} is a fraction, e.g. 0.18")
            values[name] = Decimal(str(float(changes[name])))
    for sk, value in values.items():
        table.put_item(Item={"pk": PK, "sk": sk, "value": value})
    return asdict(load(table))
