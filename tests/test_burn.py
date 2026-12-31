from datetime import date, timedelta

import pytest

import burn
from cost_context import CostContext

CTX = CostContext(usd_inr={"2026-08": 95.0}, support_rate=0.0)


def flat(first, last, cost):
    return {first + timedelta(days=n): cost for n in range((last - first).days + 1)}


def by_month(daily, day):
    """What the store would hand over for these daily costs."""
    out = {}
    for m in burn.full_months(day):
        out[m] = {i: sum(c for d, c in days.items() if (d.year, d.month) == (m.year, m.month))
                  for i, days in daily.items()}
    return out


def test_months_cross_the_year_and_short_months():
    months = burn.full_months(date(2027, 1, 5))
    assert (len(months), months[0], months[-1]) == (12, date(2026, 1, 1), date(2026, 12, 1))
    assert burn.same_days_last_month(date(2027, 1, 5)) == (date(2026, 12, 1), date(2026, 12, 5))
    # 31 March has no counterpart in February.
    assert burn.same_days_last_month(date(2026, 3, 31)) == (date(2026, 2, 1), date(2026, 2, 28))


def test_monthly_values_and_estimate():
    day = date(2026, 11, 15)
    daily = {"a": {**flat(date(2026, 6, 1), date(2026, 10, 31), 10.0),
                   **flat(date(2026, 11, 1), day, 20.0)}}
    out = burn.build(daily, by_month(daily, day), {"a": "A"}, day, CTX)
    assert out["companies"] == []
    t = out["total"]
    assert (len(t["full_months"]), t["full_months"][0]) == (12, {"month": "2025-11", "total": 0})
    assert [(m["month"], m["total"]) for m in t["full_months"][-5:]] == [
        ("2026-06", 300), ("2026-07", 310), ("2026-08", 310), ("2026-09", 300), ("2026-10", 310)]
    assert (t["to_date"], t["previous_same_days"], t["to_date_change_pct"]) == (300, 150, 100)
    assert (t["estimate"], t["estimate_change_pct"]) == (600, pytest.approx(93.5))


def test_a_company_with_no_earlier_cost_has_no_percentage():
    day = date(2026, 11, 15)
    daily = {"a": flat(date(2026, 11, 1), day, 5.0)}
    out = burn.build(daily, by_month(daily, day), {"a": "A"}, day, CTX)
    assert out["total"]["estimate_change_pct"] is None


def test_same_month_last_year_and_missing_history():
    day = date(2026, 11, 30)
    daily = {"a": {**flat(date(2025, 11, 1), date(2026, 10, 31), 10.0),
                   **flat(date(2026, 11, 1), day, 12.0)}}
    t = burn.build(daily, by_month(daily, day), {"a": "A"}, day, CTX)["total"]
    assert t["full_months"][0] == {"month": "2025-11", "total": 300}
    assert t["estimate_change_on_last_year_pct"] == 20
    # A month that could not be fetched ends the trend: no gap, no zero.
    months = by_month(daily, day)
    del months[date(2026, 8, 1)]
    t = burn.build(daily, months, {"a": "A"}, day, CTX)["total"]
    assert [m["month"] for m in t["full_months"]] == ["2026-09", "2026-10"]
    assert t["estimate_change_on_last_year_pct"] is None
