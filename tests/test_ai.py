import io
import json

import cost_reporter


def test_the_gateway_alias_picks_the_model(monkeypatch):
    sent = []

    def urlopen(req, timeout):
        sent.append(json.loads(req.data))
        return io.BytesIO(b'{"choices": [{"message": {"content": "<p>ok</p>"}}]}')

    monkeypatch.setattr(cost_reporter.urllib.request, "urlopen", urlopen)
    monkeypatch.delenv("LITELLM_MODEL", raising=False)
    assert cost_reporter.generate_ai_analysis({}, "k") == "<p>ok</p>"
    monkeypatch.setenv("LITELLM_MODEL", "my-alias")
    cost_reporter.generate_ai_analysis({}, "k")
    assert [b["model"] for b in sent] == ["cheap", "my-alias"]
    # Settings only some models accept would tie the alias to those models.
    assert all(set(b) == {"model", "messages", "max_tokens"} for b in sent)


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
