from datetime import date, timedelta

import polars as pl
import pytest

from alerts import ONGOING_DAYS, apply_memory, find_alerts

CHANGE = date(2026, 10, 1)
ACCT = "111111111111"


def frame(cost_on, report_date, partial_share=0.8, days=95):
    rows = [
        {"date": d, "account_id": ACCT, "service": "Svc", "cost": float(cost_on(d))}
        for d in (report_date - timedelta(days=n) for n in range(days))
    ]
    p = report_date + timedelta(days=1)
    rows.append({"date": p, "account_id": ACCT, "service": "Svc",
                 "cost": float(cost_on(p)) * partial_share})
    # Spend elsewhere, so the frame always covers the whole window.
    rows += [{"date": report_date - timedelta(days=n), "account_id": ACCT,
              "service": "Steady", "cost": 100.0} for n in range(days)]
    return pl.DataFrame(rows)


def kinds(cost_on, first=-1, last=40, **kw):
    """{days since CHANGE: [alert kinds]} for consecutive daily reports."""
    out = {}
    for n in range(first, last):
        rd = CHANGE + timedelta(days=n)
        out[n] = [a.kind for a in find_alerts(frame(cost_on, rd, **kw), rd, set())]
    return out


def step(before, after):
    return lambda d: after if d >= CHANGE else before


@pytest.mark.parametrize("before,after", [(0, 20), (10, 30), (10, 50), (71, 27)])
def test_a_lasting_change_is_news_once(before, after):
    k = kinds(step(before, after))
    assert k[0] == ["new"]
    assert all(k[n] == ["ongoing"] for n in range(1, ONGOING_DAYS + 1))
    assert all(k[n] == [] for n in range(ONGOING_DAYS + 1, 40))
    assert k[-1] == (["early"] if after > before else [])


def test_a_service_that_stops_is_news_once():
    k = kinds(step(3, 0))
    assert k[0] == ["new"]
    assert sum(v == ["new"] for v in k.values()) == 1
    assert all(k[n] == [] for n in range(ONGOING_DAYS + 1, 40))


def test_a_spike_resolves_the_next_day():
    k = kinds(lambda d: 137 if d == CHANGE else 9)
    assert (k[0], k[1], k[2]) == (["new"], ["resolved"], [])


def test_growing_further_alerts_again():
    def cost(d):
        n = (d - CHANGE).days
        return 10 if n < 0 else 30 if n < 3 else 80
    k = kinds(cost, partial_share=0)
    assert (k[0], k[2], k[3], k[4]) == (["new"], ["ongoing"], ["new"], ["ongoing"])


def test_weekend_dips_are_not_news():
    k = kinds(lambda d: 10 if d.weekday() >= 5 else 40, partial_share=1)
    assert not any(k.values())


def test_a_weekly_job_is_only_news_the_first_time():
    def cost(d):
        return 60 if d >= CHANGE and d.weekday() == CHANGE.weekday() else 5
    k = kinds(cost, partial_share=1)
    assert [n for n, v in k.items() if "new" in v] == [0]


def test_a_low_partial_day_is_never_flagged():
    assert not any(kinds(lambda d: 50, partial_share=0.01).values())


def test_excluded_services_and_short_history():
    rd = CHANGE
    df = frame(step(0, 20), rd)
    assert find_alerts(df, rd, {"Svc"}) == []
    assert find_alerts(frame(step(0, 20), rd, days=20), rd, set()) == []


def alerts_at(n=0):
    rd = CHANGE + timedelta(days=n)
    return find_alerts(frame(step(0, 20), rd), rd, set())


def test_an_early_warning_is_not_announced_again():
    assert [a.kind for a in apply_memory(alerts_at(), [], {(ACCT, "Svc")})] == ["ongoing"]


def test_facts_mute_until_the_limit():
    fact = {"account_id": "*", "service": "Svc", "note": "Backfill", "max_usd_per_day": None}
    [a] = apply_memory(alerts_at(), [fact], set())
    assert (a.kind, a.note) == ("expected", "Backfill")
    [a] = apply_memory(alerts_at(), [{**fact, "max_usd_per_day": 10}], set())
    assert a.kind == "new"
    [a] = apply_memory(alerts_at(), [{**fact, "account_id": "222222222222"}], set())
    assert a.kind == "new"
