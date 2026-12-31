"""Checks the AI's text against the data it was given.

Models are told to copy figures and still work some out, wrongly. Every dollar
amount and percentage must match a number in the payload, as precisely as it
was written. Under a company's name only that company's numbers count, and only
hourly figures may be called hourly. A wrong figure that happens to equal
another one still gets through.
"""

import html
import re
from typing import Any

# "$1,234", "$3.6k", "9.5%". Not "13.6x" and not dates.
_FIGURE = re.compile(r"\$\s?(\d+(?:,\d+)*(?:\.\d+)?)([kKmM]\b)?|(\d+(?:,\d+)*(?:\.\d+)?)\s?%")
_SCALE = {"": 1, "k": 1e3, "m": 1e6}


def _figures(text: str) -> list[tuple[str, float, float]]:
    """(as written, value, half a unit of its last digit)."""
    out = []
    for m in _FIGURE.finditer(text):
        digits = (m[1] or m[3]).replace(",", "")
        scale = _SCALE[(m[2] or "").lower()]
        decimals = len(digits.partition(".")[2])
        out.append((m[0], float(digits) * scale, 0.5 * 10**-decimals * scale))
    return out


def numbers(payload: Any) -> list[float]:
    """Every number in the payload, and those in titles and notes.

    Earlier analyses are left out: their figures are out of date.
    """
    if isinstance(payload, bool) or payload is None:
        return []
    if isinstance(payload, (int, float)):
        return [abs(float(payload))]
    if isinstance(payload, str):
        return [value for _, value, _ in _figures(payload)]
    if isinstance(payload, dict):
        return [n for k, v in payload.items() if k != "analysis" for n in numbers(v)]
    return [n for v in payload for n in numbers(v)]


class Checker:
    """What the payload supports: everything, per company, and per hour."""

    def __init__(self, payload: dict) -> None:
        self.known = numbers(payload)
        self.hourly = _hourly(payload)
        accounts = {a["account_name"]: a for a in payload.get("accounts", [])}
        self.companies = {
            c["company"]: numbers(c) + numbers(
                [accounts.get(a["account_name"]) for a in c["accounts"]]
            )
            for c in payload.get("companies", [])
        }

    def unsupported(self, fragment: str) -> list[str]:
        """The figures in the fragment that match nothing they could be."""
        bad: list[str] = []
        for heading, part in _by_heading(fragment):
            bad += self._wrong(part, self.companies.get(heading, self.known))
        return list(dict.fromkeys(bad))

    def _wrong(self, part: str, known: list[float]) -> list[str]:
        text = _text(part)
        bad = [w for w, v, half in _figures(text) if not _matches(v, half, known)]
        for m in _PER_HOUR.finditer(text):
            [(written, value, half)] = _figures(m["after"] or m["before"])
            if not _matches(value, half, self.hourly):
                bad.append(f"{written} an hour")
        return bad

    def prune(self, fragment: str) -> str:
        """The fragment without the lines, or failing that parts, that are wrong."""
        out = []
        for heading, part in _by_heading(fragment):
            known = self.companies.get(heading, self.known)
            part = re.sub(
                r"<(li|p)\b[^>]*>.*?</\1>",
                lambda m, known=known: "" if self._wrong(m[0], known) else m[0],
                part, flags=re.S,
            )
            out.append("" if self._wrong(part, known) else part)
        # Then whatever that left empty: lists, and headings with nothing under.
        text = re.sub(r"<(ul|ol)\b[^>]*>\s*</\1>", "", "".join(out))
        for level, following in (("h4", "h[34]"), ("h3", "h3")):
            text = re.sub(
                rf"<{level}\b[^>]*>(?:(?!</{level}>).)*</{level}>\s*(?=<{following}\b|$)",
                "", text, flags=re.S,
            )
        return text.strip()


_AMOUNT = r"\$\s?\d+(?:,\d+)*(?:\.\d+)?"
_PER_HOUR = re.compile(
    rf"(?P<after>{_AMOUNT})\s*(?:an|per|/|for the|-an-)?\s*(?:hourly|hour|hr)\b"
    rf"|\bhourly\s+(?:\w+\s+){{0,2}}(?P<before>{_AMOUNT})"
)


def _hourly(payload: Any) -> list[float]:
    if isinstance(payload, list):
        return [n for v in payload for n in _hourly(v)]
    if not isinstance(payload, dict):
        return []
    return [
        n for k, v in payload.items()
        for n in (numbers(v) if k.endswith("_hourly") else _hourly(v))
    ]


def _matches(value: float, half: float, known: list[float]) -> bool:
    # A little slack for "$13,000" where the data says 12,988.
    slack = max(half * 1.02, value * 0.002 if value >= 1000 else 0)
    return any(abs(n - value) <= slack for n in known)


def _text(fragment: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", fragment))


def _by_heading(fragment: str) -> list[tuple[str, str]]:
    """The fragment cut before each heading, with the heading's text."""
    out = []
    for part in re.split(r"(?=<h[34]\b)", fragment):
        m = re.match(r"<h[34]\b[^>]*>(.*?)</h[34]>", part, re.S)
        out.append((_text(m[1]).strip() if m else "", part))
    return out
