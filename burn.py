"""Burn and forecast per company: recent months, this month, and the trend.

Every figure is pre-tax with AWS Support included at the context rate, past
months too, so this agrees with the month figures elsewhere in the report.

Summed here, not by the AI: language models are unreliable at adding up.
"""

from collections.abc import Callable
from datetime import date, timedelta

from cost_context import CostContext

OTHER = "Other accounts"
# With the current month, a 13-month trend line that starts at the same month
# last year. Cost Explorer's history does not go much further back by default.
FULL_MONTHS = 12
ONE_DAY = timedelta(days=1)


def _month(day: date, back: int = 0) -> tuple[date, date]:
    """First and last day of the month `back` months before `day`'s."""
    index = day.year * 12 + day.month - 1 - back
    start = date(index // 12, index % 12 + 1, 1)
    return start, (start + timedelta(days=31)).replace(day=1) - ONE_DAY


def full_months(day: date) -> list[date]:
    """First days of the full months build() wants, oldest first."""
    return [_month(day, back)[0] for back in range(FULL_MONTHS, 0, -1)]


def same_days_last_month(day: date) -> tuple[date, date]:
    """As many days into last month, which may be shorter."""
    start, end = _month(day, 1)
    return start, min(start + timedelta(days=day.day - 1), end)


def build(
    daily: dict[str, dict[date, float]],
    months: dict[date, dict[str, float]],
    names: dict[str, str],
    day: date,
    context: CostContext,
) -> dict:
    """Figures for the reported accounts, `names`.

    `daily` is usage per account and day, at least since last month began;
    `months` is usage per full month and account. The trend goes back to the
    first month missing from it: a gap is never shown as zero.

    Only reported accounts count, in past months too. `companies` is empty
    when the context file names none; accounts it does not assign are listed as
    "Other accounts", so companies always add up to `total`.
    """
    support = 1 + context.support_rate
    month_start, month_end = _month(day)
    past: list[date] = []
    for m in reversed(full_months(day)):
        if m not in months:
            break
        past.insert(0, m)
    same_days = same_days_last_month(day)

    def usage(ids: list[str], first: date, last: date) -> float:
        return sum(
            cost for i in ids for d, cost in daily.get(i, {}).items()
            if first <= d <= last
        )

    def figures(ids: list[str]) -> dict:
        full = [sum(months[m].get(i, 0.0) for i in ids) for m in past]
        so_far = usage(ids, month_start, day)
        before = usage(ids, *same_days)
        run_rate = usage(ids, day - timedelta(days=6), day) / 7
        estimate = so_far + run_rate * (month_end - day).days
        return {
            "full_months": [
                {"month": f"{m:%Y-%m}", "total": round(total * support, 2)}
                for m, total in zip(past, full)
            ],
            "to_date": round(so_far * support, 2),
            "previous_same_days": round(before * support, 2),
            "to_date_change_pct": _change(so_far, before),
            "estimate": round(estimate * support, 2),
            "estimate_change_pct": _change(estimate, full[-1]),
            "estimate_change_on_last_year_pct": (
                _change(estimate, full[0]) if len(full) == FULL_MONTHS else None
            ),
        }

    groups: dict[str, list[str]] = {}
    if context.companies:
        for i in names:
            company = context.companies.get(i, OTHER)
            groups.setdefault(company, []).append(i)

    by_estimate: Callable[[dict], float] = lambda x: -x["estimate"]
    return {
        "same_days": [d.isoformat() for d in same_days],
        "total": figures(list(names)),
        "companies": sorted(
            (
                {
                    "company": company,
                    "account_ids": ids,
                    **figures(ids),
                    "accounts": sorted(
                        ({"account_name": names[i], **figures([i])} for i in ids),
                        key=by_estimate,
                    ),
                }
                for company, ids in groups.items()
            ),
            key=by_estimate,
        ),
    }


def _change(now: float, before: float) -> float | None:
    return round((now - before) / before * 100, 1) if before >= 1 else None
