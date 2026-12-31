import io
import json

import pytest

import cost_reporter
import figure_check as fc

DATA = {"day": 128.8, "estimate": 12988.4, "pct": -39.7, "alerts": [{"title": "S3 is down 61%"}],
        "memory": {"previous_reports": [{"analysis": "costs $777"}], "facts": [{"note": "up to $40 a day"}]}}
CHECK = fc.Checker(DATA)


@pytest.mark.parametrize("ok", ["$129 a day", "$128.80", "$13,000", "$13k", "down 39.7%", "40%", "61%", "$40", "13.6x", "Dec 10"])
def test_figures_from_the_data_pass(ok):
    assert CHECK.unsupported(f"<p>{ok}</p>") == []


@pytest.mark.parametrize("bad", ["$3.6k", "$30K", "$130", "$128.90", "41%", "$777"])
def test_other_figures_do_not(bad):
    assert CHECK.unsupported(f"<li><strong>{bad}</strong> a day</li>") == [bad]


def test_prune_drops_wrong_lines_and_what_they_leave_empty():
    out = CHECK.prune(
        "<p>Now $129.</p><h3>A</h3><h4>One</h4><ul><li>$5</li></ul><h4>Two</h4><ul><li>$6</li><li>fine</li></ul>"
        "<h3>B</h3><ul><li>$7</li></ul><h3>C</h3>loose $8<h3>D</h3><p>ok</p>")
    assert out == "<p>Now $129.</p><h3>A</h3><h4>Two</h4><ul><li>fine</li></ul><h3>D</h3><p>ok</p>"


@pytest.mark.parametrize("replies, expected", [
    (["<p>$129</p>"], "<p>$129</p>"),
    (["<p>$5</p>", "<p>$129</p>"], "<p>$129</p>"),
    (["<p>a</p><p>$5</p>", "<p>b</p><p>$6</p>"], "<p>b</p>"),
    (["<p>a</p><p>$5</p>", ""], "<p>a</p>"),
    (["<p>$5</p>", "<p>$5</p>"], None),
])
def test_wrong_figures_get_one_more_try(monkeypatch, replies, expected):
    asked = []

    def urlopen(req, timeout):
        asked.append(json.loads(req.data)["messages"])
        body = {"choices": [{"message": {"content": replies[len(asked) - 1]}}]}
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setenv("LITELLM_BASE_URL", "https://gateway.invalid")
    monkeypatch.setattr(cost_reporter.urllib.request, "urlopen", urlopen)
    assert cost_reporter.generate_ai_analysis(DATA, "k") == expected
    assert len(asked) == len(replies)
    if len(asked) == 2:
        assert "$5" in asked[1][-1]["content"]


def test_a_company_may_only_quote_its_own_figures():
    check = fc.Checker({
        "burn_total": {"estimate": 300.0},
        "companies": [{"company": "A & B", "estimate": 100.0, "accounts": [{"account_name": "Prod"}]},
                      {"company": "C", "estimate": 200.0, "accounts": []}],
        "accounts": [{"account_name": "Prod", "day": 7.0}]})
    page = "<p>$300</p><h3>Burn Drivers</h3><h4>A &amp; B</h4><ul><li>$100 and $7</li><li>$300</li></ul><h4>C</h4><p>$200</p>"
    assert check.unsupported(page) == ["$300"]
    assert check.prune(page) == page.replace("<li>$300</li>", "")
    assert check.unsupported("<h3>Key Movements</h3><p>$300 and $200</p>") == []


@pytest.mark.parametrize("text, bad", [
    ("Buy at $1.62 an hour to save $292 a month", []), ("$1.62/hr", []), ("$1.62 hourly", []),
    ("$5, then", ["$5"]), ("spiked to $13.33 an hour", ["$13.33 an hour"]), ("$13.33 for the hour", ["$13.33 an hour"]),
    ("hourly hit $13.33", ["$13.33 an hour"]), ("$13.33 a day", []),
])
def test_only_hourly_figures_are_called_hourly(text, bad):
    check = fc.Checker({"sp": {"buy_hourly": 1.6234, "saving": 292}, "now": 13.33})
    assert check.unsupported(f"<li>{text}</li>") == bad


def test_markdown_bold_becomes_html():
    assert cost_reporter._strip_html_fences("```html\n<p>**$5** a day</p>\n```") == "<p><strong>$5</strong> a day</p>"
