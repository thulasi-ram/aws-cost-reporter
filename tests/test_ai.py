import io
import json

import cost_reporter


def test_the_gateway_alias_picks_the_model(monkeypatch):
    sent = []

    def urlopen(req, timeout):
        sent.append(json.loads(req.data))
        return io.BytesIO(b'{"choices": [{"message": {"content": "<p>ok</p>"}}]}')

    monkeypatch.setattr(cost_reporter.urllib.request, "urlopen", urlopen)
    monkeypatch.setenv("LITELLM_BASE_URL", "https://gateway.invalid/")
    monkeypatch.delenv("LITELLM_MODEL", raising=False)
    assert cost_reporter.generate_ai_analysis({}, "k") == "<p>ok</p>"
    monkeypatch.setenv("LITELLM_MODEL", "my-alias")
    cost_reporter.generate_ai_analysis({}, "k")
    assert [b["model"] for b in sent] == ["cheap", "my-alias"]
    # Settings only some models accept would tie the alias to those models.
    assert all(set(b) == {"model", "messages", "max_tokens"} for b in sent)


def test_no_gateway_address_means_no_analysis(monkeypatch):
    monkeypatch.setenv("LITELLM_API_KEY", "k")
    monkeypatch.delenv("LITELLM_BASE_URL", raising=False)
    assert cost_reporter.maybe_generate_ai_analysis(*[None] * 8) == (None, False)


def test_the_ai_is_given_differences_not_asked_for_them():
    month = {"full_months": [{"month": "a", "total": 90.0}, {"month": "b", "total": 100.0}],
             "to_date": 60.0, "previous_same_days": 50.0, "estimate": 120.0}
    out = cost_reporter._with_changes(
        {**month, "estimate_change_on_last_year_pct": 33.3,
         "accounts": [{**month, "estimate_change_on_last_year_pct": None}]})
    assert (out["to_date_change"], out["estimate_change_on_last_month"],
            out["estimate_change_on_last_year"]) == (10.0, 20.0, 30.0)
    assert out["accounts"][0]["estimate_change_on_last_month"] == 20.0
    assert "estimate_change_on_last_year" not in out["accounts"][0]


def test_every_section_lands_in_a_tab():
    def h(title):
        return f"<h3>{title}</h3><p>{title} text</p>"
    tabs = cost_reporter._analysis_tabs(
        "<p>sum</p>" + h("1. Burn Drivers") + h("Trend Snapshot") + h("Savings Opportunities")
        + h("Something new") + h("Recommended Actions"))
    assert tabs == {
        "Analysis": "<p>sum</p>" + h("Trend Snapshot") + h("Something new"),
        "Burn drivers": "<p>1. Burn Drivers text</p>",
        "Actions": h("Recommended Actions") + h("Savings Opportunities"),
    }
    assert cost_reporter._analysis_tabs("<p>sum</p>") == {"Analysis": "<p>sum</p>"}
