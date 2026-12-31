from datetime import date

import boto3
import pytest
from botocore.stub import ANY, Stubber

import cost_reporter


@pytest.mark.parametrize("monthly,keys,service", [
    (False, ["111111111111", "Amazon Redshift"], "Amazon Redshift"),
    (True, ["111111111111"], ""),
])
def test_daily_costs_by_service_or_monthly_account_totals(monkeypatch, monthly, keys, service):
    ce = boto3.client("ce", region_name="us-east-1")
    monkeypatch.setattr(cost_reporter.boto3, "client", lambda *_, **__: ce)
    groups = [{"Type": "DIMENSION", "Key": k} for k in ("LINKED_ACCOUNT", "SERVICE")[: len(keys)]]
    with Stubber(ce) as stub:
        # The stub checks the request against the real API's shape.
        stub.add_response("get_cost_and_usage", {"ResultsByTime": [{
            "TimePeriod": {"Start": "2026-07-01", "End": "2026-07-02"},
            "Groups": [{"Keys": keys, "Metrics": {"AmortizedCost": {"Amount": "5", "Unit": "USD"}}}],
        }]}, {"TimePeriod": ANY, "Granularity": "MONTHLY" if monthly else "DAILY", "Metrics": ["AmortizedCost"],
              "GroupBy": groups, "Filter": ANY})
        rows = cost_reporter.fetch_cost_data(date(2026, 7, 1), date(2026, 7, 2), monthly)
    assert rows == [{"date": date(2026, 7, 1), "account_id": "111111111111",
                     "service": service, "cost": 5.0}]
