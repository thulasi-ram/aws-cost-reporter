"""What is stored, for how long, and what happens when storage fails."""

import dataclasses
from datetime import date, timedelta

import boto3
import polars as pl
import pytest
from moto import mock_aws

import cost_reporter
from cost_store import CostStore

RD = date(2026, 10, 20)
TODAY = RD + timedelta(days=2)
END = RD + timedelta(days=2)
START = RD - timedelta(days=94)


@pytest.fixture
def table():
    with mock_aws():
        boto3.client("dynamodb").create_table(
            TableName="t", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": k, "AttributeType": "S"} for k in ("pk", "sk")])
        yield boto3.resource("dynamodb").Table("t")


def fetcher(calls):
    def fetch(start, end):
        calls.append((start, end))
        return pl.DataFrame([
            {"date": start + timedelta(days=n), "account_id": "1", "service": s, "cost": 0.1 + n / 7}
            for n in range((end - start).days) for s in ("A", "B")])
    return fetch


def test_only_unsettled_days_are_fetched_again(table):
    calls = []
    first = CostStore(table, today=TODAY).costs(START, END, fetcher(calls))
    CostStore(table, today=TODAY).costs(START, END, fetcher(calls))
    tomorrow = TODAY + timedelta(days=1)
    CostStore(table, today=tomorrow).costs(START + timedelta(days=1), END + timedelta(days=1), fetcher(calls))
    assert calls[0] == (START, END)
    # Five days old is settled, so the last four are fetched each time.
    assert calls[1] == (TODAY - timedelta(days=4), END)
    assert calls[2] == (tomorrow - timedelta(days=5), END + timedelta(days=1))
    assert first["date"].min() == START and first["date"].n_unique() == 96


def test_a_missed_week_fills_itself(table):
    calls = []
    CostStore(table, today=TODAY).costs(START, END, fetcher(calls))
    week = timedelta(days=7)
    CostStore(table, today=TODAY + week).costs(START + week, END + week, fetcher(calls))
    assert calls[1] == (TODAY - timedelta(days=4), END + week)


def test_nothing_is_written_when_read_only_or_without_a_table(table):
    calls = []
    for store in (CostStore(), CostStore(table, writable=False, today=TODAY)):
        store.costs(START, END, fetcher(calls))
    assert calls == [(START, END)] * 2
    assert table.scan()["Count"] == 0


def test_a_broken_table_only_costs_a_fetch():
    class Broken:
        def query(self, **_):
            raise RuntimeError("down")

        def batch_writer(self):
            raise RuntimeError("down")
    calls = []
    df = CostStore(Broken(), today=TODAY).costs(START, END, fetcher(calls))
    assert calls == [(START, END)] and df["date"].n_unique() == 96


def test_a_month_is_fetched_once_and_kept_as_it_leaves_the_window(table):
    calls = []

    def fetch(start, end):
        calls.append((start, end))
        return [{"date": date(2026, m, 1), "account_id": "1", "service": "", "cost": 10.0 * m}
                for m in range(start.month, end.month)]

    def usage(start, end):
        days = (end - start).days
        return pl.DataFrame([{"date": start + timedelta(days=n), "account_id": "1", "service": "A",
                              "cost": 1.0} for n in range(days)])
    needed = [date(2026, m, 1) for m in range(5, 10)]
    out = CostStore(table, today=TODAY).months(needed, usage(START, END), START, fetch)
    assert calls == [(date(2026, 5, 1), date(2026, 8, 1))]
    assert out[date(2026, 5, 1)] == {"1": 50} and out[date(2026, 9, 1)] == {"1": 30}
    # Weeks later August is out of the window: it comes from the store.
    later = date(2026, 11, 20)
    start = later - timedelta(days=94)
    needed = [date(2026, m, 1) for m in range(6, 11)]
    out = CostStore(table, today=later).months(needed, usage(start, later), start, fetch)
    assert len(calls) == 1
    assert out[date(2026, 8, 1)] == {"1": 31}


def snapshot(**kw):
    values = {f.name: 0.0 for f in dataclasses.fields(cost_reporter.CommitmentSummary)}
    return cost_reporter.CommitmentSummary(**{
        **values, "sp_daily": [], "ri_daily": [], "per_account": [], "on_demand_projection": [],
        "sp_inventory": [], "sp_inventory_visible": True, "complete": True, **kw})


def test_commitments_refresh_weekly_but_expiries_stay_current(table, monkeypatch):
    built = []

    def build(day, account_map):
        built.append(day)
        return snapshot(as_of=day.isoformat(), sp_avg_util_pct=97.0)
    plans = [{"plan_id": "p", "hourly": 2.0, "days_left": 20}, {"plan_id": "q", "hourly": 3.0, "days_left": 80}]
    monkeypatch.setattr(cost_reporter, "build_commitment_summary", build)
    monkeypatch.setattr(cost_reporter, "_fetch_sp_inventory", lambda: (plans, True))
    got = [cost_reporter.load_commitments(RD + timedelta(days=n), {}, CostStore(table)) for n in range(8)]
    assert built == [RD, RD + timedelta(days=7)]
    assert (got[6].as_of, got[6].sp_avg_util_pct) == (RD.isoformat(), 97.0)
    assert (got[6].sp_expiring_30d_hourly, got[6].sp_expiring_90d_hourly) == (2.0, 5.0)
    # An older report must not use a newer snapshot.
    cost_reporter.load_commitments(RD - timedelta(days=1), {}, CostStore(table))
    assert built[-1] == RD - timedelta(days=1)


def test_a_partly_failed_snapshot_is_not_kept(table, monkeypatch):
    monkeypatch.setattr(cost_reporter, "build_commitment_summary",
                        lambda *_, **__: snapshot(complete=False))
    cost_reporter.load_commitments(RD, {}, CostStore(table))
    assert table.scan()["Count"] == 0


@pytest.mark.parametrize("code,complete", [("DataUnavailableException", True), ("ThrottlingException", False)])
def test_no_data_is_complete_but_an_error_is_not(monkeypatch, code, complete):
    class CE:
        def __getattr__(self, name):
            def call(**_):
                raise cost_reporter.ClientError({"Error": {"Code": code, "Message": ""}}, name)
            return call
    monkeypatch.setattr(cost_reporter.boto3, "client", lambda *_, **__: CE())
    assert cost_reporter.build_commitment_summary(RD, account_map={"1": "A"}).complete is complete
