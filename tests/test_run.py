"""The whole daily run against mocked AWS, plus the web side of the router."""

import json
from datetime import date, timedelta

import boto3
import polars as pl
import pytest
from moto import mock_aws

BUCKET, TABLE, PARAM = "reports", "history", "/secrets"
ACCOUNTS = {"111111111111": "Prod", "222222222222": "Tools"}
RD = date(2026, 10, 20)


def cost_rows():
    rows = []
    for n in range(-1, 95):
        d = RD - timedelta(days=n)
        scale = 0.7 if n == -1 else 1
        rows += [
            {"date": d, "account_id": "111111111111", "service": "Amazon Redshift", "cost": 100.0 * scale},
            {"date": d, "account_id": "111111111111", "service": "AWS Glue",
             "cost": (20.0 if d >= RD else 0.0) * scale},
            {"date": d, "account_id": "222222222222", "service": "AmazonCloudWatch", "cost": 5.0 * scale},
        ]
    return pl.DataFrame(rows)


@pytest.fixture
def run(monkeypatch):
    with mock_aws():
        s3 = boto3.client("s3")
        s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "ap-south-1"})
        boto3.client("dynamodb").create_table(
            TableName=TABLE, BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": k, "AttributeType": "S"} for k in ("pk", "sk")])
        boto3.client("ssm").put_parameter(Name=PARAM, Type="SecureString", Value=json.dumps({
            "slack_webhook_url": "https://example.invalid/x", "report_link_key": "k",
            "litellm_api_key": "sk-test", "litellm_base_url": "https://gateway.invalid"}))
        for k, v in {"S3_BUCKET": BUCKET, "DYNAMODB_TABLE": TABLE, "SECRETS_SSM_PARAM": PARAM,
                     "REPORT_LINK_BASE_URL": "https://api.example"}.items():
            monkeypatch.setenv(k, v)

        import cost_reporter
        import lambda_handler as lh
        import link_handler
        import router
        for mod in (lh, link_handler):
            monkeypatch.setattr(mod, "_S3", boto3.client("s3"))
            monkeypatch.setattr(mod, "_SSM", boto3.client("ssm"))
        monkeypatch.setattr(link_handler, "_secret_cache", None)
        monkeypatch.setattr(lh, "_DDB", boto3.resource("dynamodb"))
        router.handler({"configure": {"companies": {"111111111111": "Entity A"},
                                      "usd_inr": {"2026-10": 96.0}}}, None)
        sent = {"slack": [], "ai": [], "days": [], "months": []}

        def fetch_days(start, end):
            sent["days"].append((start, end))
            return cost_rows().filter(pl.col("date").is_between(start, end - timedelta(days=1)))
        monkeypatch.setattr(lh, "fetch_account_map", lambda: ACCOUNTS)
        monkeypatch.setattr(lh, "build_cost_dataframe", fetch_days)
        monkeypatch.setattr(cost_reporter, "build_commitment_summary", lambda *_, **__: None)

        def earlier(start, end, monthly_totals):
            assert monthly_totals and start.day == end.day == 1
            sent["months"].append((start, end))
            months, m = [], start
            while m < end:
                months.append(m)
                m = (m + timedelta(days=31)).replace(day=1)
            return [{"date": m, "account_id": i, "service": "", "cost": c}
                    for m in months for i, c in (("111111111111", 3000.0), ("222222222222", 150.0))]
        monkeypatch.setattr(cost_reporter, "fetch_cost_data", earlier)
        monkeypatch.setattr(lh, "_post_slack", lambda _url, p: sent["slack"].append(p))

        def ai(payload, _key):
            sent["ai"].append(json.loads(json.dumps(payload)))
            return f"<p>Summary {payload['report_date']}.</p><h3>Actions</h3><ul><li>Check Glue</li></ul>"
        monkeypatch.setattr(cost_reporter, "generate_ai_analysis", ai)
        yield lambda event: router.handler(event, None), sent


def test_daily_run_remembers_and_follows_up(run):
    invoke, sent = run
    yesterday = (RD - timedelta(days=1)).isoformat()
    assert invoke({"date": yesterday})["status"] == "success"
    assert invoke({"date": RD.isoformat()})["status"] == "success"
    first, second = sent["ai"]
    assert first["memory"] == {"previous_reports": [], "facts": []}
    [prev] = second["memory"]["previous_reports"]
    assert prev["date"] == yesterday
    assert "Check Glue" in prev["analysis"] and "<" not in prev["analysis"]
    # Same input, same result: a re-run must not read its own output.
    invoke({"date": RD.isoformat()})
    assert sent["ai"][2] == second

    text = json.dumps(sent["slack"][0], ensure_ascii=False)
    assert "Early sign" in text and "Glue is new" in text
    # Warned about yesterday, so it is not announced as new again.
    assert "Ongoing" in json.dumps(sent["slack"][1])
    assert all(len(p["blocks"]) <= 50 for p in sent["slack"])
    assert "₹" in text


def test_burn_is_divided_by_company(run):
    invoke, sent = run
    invoke({"date": RD.isoformat()})
    [payload] = sent["ai"]
    a, other = payload["companies"]
    assert (a["company"], other["company"]) == ("Entity A", "Other accounts")
    assert [x["account_name"] for x in a["accounts"]] == ["Prod"]
    assert [x["account_name"] for x in other["accounts"]] == ["Tools"]
    total = payload["burn_total"]
    for key in ("to_date", "previous_same_days", "estimate"):
        assert a[key] + other[key] == pytest.approx(total[key], abs=0.02)
    # The page, the month header and the AI quote one set of figures.
    assert total["estimate"] == payload["org_burn"]["eom_projection"]
    assert total["to_date"] == payload["org_burn"]["mtd"]
    # Months before the 95-day window come from the extra query.
    assert other["full_months"][0] == {"month": "2025-10", "total": pytest.approx(150 * 1.026)}
    assert sent["months"] == [(date(2025, 10, 1), date(2026, 8, 1))]


def test_the_next_day_fetches_only_what_is_new(run):
    invoke, sent = run
    before = RD - timedelta(days=1)
    invoke({"date": before.isoformat()})
    invoke({"date": RD.isoformat()})
    [first, second] = sent["days"]
    assert first == (before - timedelta(days=94), RD + timedelta(days=1))
    # Every day is long settled by the real clock, up to the first run's last.
    assert second == (RD + timedelta(days=1), RD + timedelta(days=2))
    assert len(sent["months"]) == 1
    # What came from the store is what a full fetch gives.
    invoke({"date": RD.isoformat(), "refresh": True})
    assert sent["days"][2] == (RD - timedelta(days=94), RD + timedelta(days=2))
    assert sent["ai"][2] == sent["ai"][1]


def test_a_report_still_goes_out_without_the_longer_history(run, monkeypatch):
    import cost_reporter
    from botocore.exceptions import ClientError
    invoke, sent = run

    def refuse(*_, **__):
        raise ClientError({"Error": {"Code": "ValidationException", "Message": "too old"}}, "GetCostAndUsage")
    monkeypatch.setattr(cost_reporter, "fetch_cost_data", refuse)
    assert invoke({"date": RD.isoformat()})["status"] == "success"
    months = [m["month"] for m in sent["ai"][0]["burn_total"]["full_months"]]
    assert months == ["2026-08", "2026-09"]


def test_facts_mute_an_alert_and_reach_the_ai(run):
    invoke, sent = run
    out = invoke({"remember": {"service": "AWS Glue", "note": "Planned backfill", "until": "2026-12-31"}})
    assert out["status"] == "remembered" and not sent["slack"]
    invoke({"date": RD.isoformat()})
    assert "Glue" not in sent["slack"][0]["blocks"][4]["text"]["text"]
    assert sent["ai"][0]["memory"]["facts"][0]["note"] == "Planned backfill"
    # An expired fact stops applying.
    invoke({"remember": {"service": "AWS Glue", "note": "done", "until": "2026-10-01"}})
    invoke({"date": RD.isoformat()})
    assert "Glue" in sent["slack"][1]["blocks"][4]["text"]["text"]
    with pytest.raises(ValueError):
        invoke({"remember": {"service": "AWS Glue"}})


def web(path, token="", **extra):
    return {"rawPath": path, "queryStringParameters": {"t": token},
            "requestContext": {"http": {"method": "GET", "path": path}}, **extra}


def test_links_redirect_and_the_web_cannot_start_a_report(run):
    from link_handler import link_token
    invoke, sent = run
    invoke({"date": RD.isoformat()})
    path, good = f"/r/{RD}", link_token("k", RD.isoformat())
    ok = invoke(web(path, good))
    assert ok["statusCode"] == 302 and f"reports/{RD}/report.html" in ok["headers"]["Location"]
    assert invoke(web(path, "wrong"))["statusCode"] == 404
    before = len(sent["slack"])
    sneaky = web("/r/2026-10-19", good, date="2026-10-19", remember={"service": "x", "note": "y"},
                 configure={"gst_rate": 0})
    assert invoke(sneaky)["statusCode"] == 404
    assert len(sent["slack"]) == before


def test_links_do_not_load_the_pipeline():
    import subprocess, sys
    from pathlib import Path
    code = ("import sys, router; sys.exit(any(m in sys.modules for m in "
            "('polars', 'cost_reporter', 'lambda_handler')))")
    assert subprocess.run([sys.executable, "-c", code],
                          cwd=Path(__file__).resolve().parent.parent).returncode == 0
