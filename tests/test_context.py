from datetime import date

import boto3
import pytest
from moto import mock_aws

import cost_context as cc

RATES = {"2026-04": 93.0, "2026-08": 95.0}


@pytest.fixture
def table():
    with mock_aws():
        yield boto3.resource("dynamodb").create_table(
            TableName="t", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": k, "AttributeType": "S"} for k in ("pk", "sk")])


def test_fx_uses_the_month_or_the_latest_before_it():
    ctx = cc.CostContext(usd_inr=RATES)
    assert ctx.fx(date(2026, 8, 3)) == (95.0, "2026-08")
    assert ctx.fx(date(2026, 6, 3)) == (93.0, "2026-04")
    assert ctx.fx(date(2026, 12, 30)) == (95.0, "2026-08")
    assert ctx.fx(date(2026, 1, 1)) == (93.0, "2026-04")


def test_month_figures():
    ctx = cc.CostContext(support_rate=0.02)
    m = ctx.month_figures(usage=2000, daily_avg=100, day=date(2026, 4, 20))
    assert m["mtd"] == pytest.approx(2040)
    assert m["estimate"] == pytest.approx(3060)
    last = ctx.month_figures(usage=3000, daily_avg=100, day=date(2026, 4, 30))
    assert last["mtd"] == last["estimate"]


def test_settings_are_saved_one_by_one(table):
    assert cc.load(table) == cc.CostContext()
    cc.configure(table, {"companies": {"111111111111": "A", "222222222222": "B"}, "usd_inr": RATES})
    out = cc.configure(table, {"companies": {"222222222222": ""}, "gst_rate": 0.2})
    assert out == {"usd_inr": RATES, "gst_rate": 0.2, "support_rate": 0.026,
                   "companies": {"111111111111": "A"}}
    # Settings never expire, unlike everything else in the table.
    assert all("expires_at" not in i for i in table.scan()["Items"])


@pytest.mark.parametrize("bad", [
    {}, {"usd_inr": {"2026-04": 0}}, {"usd_inr": {"April": 93}}, {"gst_rate": 18},
    {"companies": {"prod": "A"}}, {"accounts": {"111111111111": "A"}},
])
def test_bad_settings_save_nothing(table, bad):
    with pytest.raises(ValueError):
        cc.configure(table, {**({"support_rate": 0.5} if bad else {}), **bad})
    assert cc.load(table) == cc.CostContext()


def test_storage_problems_fall_back_to_defaults():
    class Broken:
        def query(self, **_):
            raise RuntimeError("AccessDenied")
    assert cc.load(Broken()) == cc.CostContext()
