"""What changed, told once.

The old rules compared a day with its own trailing 30-day average. After a real
step up that average needs weeks to catch up, so one new steady service was
reported as an anomaly 16 days running. Here a change opens an *episode*:

    new       the day it starts (or grows by another ESCALATE_RATIO)
    early     the partial day already clears the bar; it can only go up
    ongoing   the following ONGOING_DAYS days, one quiet line
    resolved  the day it comes back
    expected  matches a fact somebody recorded, so it is not an alert

After ONGOING_DAYS the new level is simply the usual level.

Episodes are found by replaying the rules over the fetched history rather than
by storing state, so a re-run or a backfill gives the same answer as the
original run. What replay cannot know (what readers were told, what they
consider expected) comes from memory.py via `apply_memory`.
"""

from dataclasses import dataclass, replace
from datetime import date, timedelta

import polars as pl

DOD_PCT_THRESHOLD = 30.0        # flag day-over-day moves larger than this %
DOD_ABS_THRESHOLD_USD = 5.0     # ...and larger than this $ amount
ANOMALY_MULTIPLIER = 2.0        # day >= N x 30d avg
ANOMALY_MIN_USD = 5.0
NEW_SERVICE_MIN_USD = 1.0
DROPPED_SERVICE_MIN_AVG_USD = 1.0
ZERO_USD = 0.01

ONGOING_DAYS = 7
ESCALATE_RATIO = 1.5            # re-alert when the change grows this much
SETTLED_MEMORY_DAYS = 60        # how long a settled level replaces the 30d avg
BASELINE_DAYS = 30

KIND_ORDER = {"new": 0, "early": 1, "ongoing": 2, "resolved": 3, "expected": 4}


@dataclass(frozen=True)
class Alert:
    kind: str
    account_id: str
    service: str
    was: float       # usual $/day before the change
    now: float       # $/day on the report day (partial day for `early`)
    peak: float      # level that raised the alert
    since: date
    note: str = ""

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "account_id": self.account_id,
            "service": self.service,
            "was": round(self.was, 2),
            "now": round(self.now, 2),
            "peak": round(self.peak, 2),
            "since": self.since.isoformat(),
            "note": self.note,
        }


@dataclass
class _Episode:
    start: int
    alerted: int
    was: float
    level: float


@dataclass
class _State:
    kind: str | None = None          # kind on the last replayed day
    episode: _Episode | None = None  # open, or the one that just resolved
    settled: tuple[float, int] | None = None  # (usual level, day it settled)


def _moved(a: float, b: float) -> bool:
    """a differs from b by enough to be worth a line."""
    diff = abs(a - b)
    return diff >= DOD_ABS_THRESHOLD_USD and (
        b < ZERO_USD or diff / b * 100 >= DOD_PCT_THRESHOLD
    )


def _usual(state: _State, i: int) -> float | None:
    if state.settled and i - state.settled[1] <= SETTLED_MEMORY_DAYS:
        return state.settled[0]
    return None


def _trigger(v: list[float], i: int, state: _State) -> float | None:
    """The level a change on day i moved away from, or None if nothing did."""
    y, d, week_ago = v[i], v[i - 1], v[i - 7]
    before = sum(v[i - BASELINE_DAYS:i]) / BASELINE_DAYS
    usual = _usual(state, i)

    if before * BASELINE_DAYS < ZERO_USD:
        return 0.0 if y >= NEW_SERVICE_MIN_USD else None
    if y < ZERO_USD:
        gone = before if usual is None else usual
        return gone if gone >= DROPPED_SERVICE_MIN_AVG_USD else None
    # A weekly job or a quiet weekend looks like last week; that is not news.
    if not _moved(y, week_ago):
        return None
    if _moved(y, d) and (y > d) == (y > week_ago):
        return d
    avg = sum(v[i - BASELINE_DAYS + 1:i + 1]) / BASELINE_DAYS
    bar = max(avg, usual or 0.0)
    if y >= ANOMALY_MIN_USD and y >= ANOMALY_MULTIPLIER * bar:
        return before if usual is None else usual
    return None


def _replay(v: list[float]) -> _State:
    """Walk the rules forward; the last element is the report day."""
    st = _State()
    for i in range(BASELINE_DAYS, len(v)):
        y = v[i]
        ep = st.episode if st.kind in ("new", "ongoing") else None
        if ep is None:
            was = _trigger(v, i, st)
            st.kind, st.episode = (
                (None, None) if was is None else ("new", _Episode(i, i, was, y))
            )
            continue
        size, gap = ep.level - ep.was, y - ep.was
        if gap * size <= 0 or abs(gap) < abs(size) / 2:
            st.kind = "resolved"
        elif (
            abs(gap) >= ESCALATE_RATIO * abs(size)
            and abs(y - ep.level) >= DOD_ABS_THRESHOLD_USD
        ):
            ep.level, ep.alerted, st.kind = y, i, "new"
        elif i - ep.alerted > ONGOING_DAYS:
            st.settled, st.kind, st.episode = (y, i), None, None
        else:
            st.kind = "ongoing"
    return st


def _early(v: list[float], partial: float, st: _State) -> float | None:
    """Usual level if the unfinished day already clears the bar.

    Only rises are checked: Cost Explorer is still filling that day in, so a
    low figure is expected and a high one can only go higher.
    """
    i = len(v)
    before = sum(v[-BASELINE_DAYS:]) / BASELINE_DAYS
    if st.kind in ("new", "ongoing"):
        ep = st.episode
        grew = partial - ep.was >= ESCALATE_RATIO * (ep.level - ep.was) > 0
        return ep.was if grew and partial - ep.level >= DOD_ABS_THRESHOLD_USD else None
    if before * BASELINE_DAYS < ZERO_USD:
        return 0.0 if partial >= NEW_SERVICE_MIN_USD else None
    usual = _usual(st, i)
    bar = max(before, usual or 0.0)
    if (
        partial >= ANOMALY_MIN_USD
        and partial >= ANOMALY_MULTIPLIER * bar
        and _moved(partial, v[i - 7])
    ):
        return before if usual is None else usual
    return None


def find_alerts(
    df: pl.DataFrame, report_date: date, exclude: set[str]
) -> list[Alert]:
    """Every alert for `report_date`, most important first.

    `df` has columns date, account_id, service, cost and ends on the partial
    day (report_date + 1). Services in `exclude` are ignored.
    """
    if df.is_empty():
        return []
    start = df["date"].min()
    days = (report_date - start).days + 1
    if days <= BASELINE_DAYS:
        return []

    by_key: dict[tuple[str, str], dict[date, float]] = {}
    for r in df.iter_rows(named=True):
        if r["service"] in exclude:
            continue
        per_day = by_key.setdefault((r["account_id"], r["service"]), {})
        per_day[r["date"]] = per_day.get(r["date"], 0.0) + r["cost"]

    out: list[Alert] = []
    for (account_id, service), per_day in by_key.items():
        v = [per_day.get(start + timedelta(days=n), 0.0) for n in range(days)]
        partial = per_day.get(report_date + timedelta(days=1), 0.0)
        st = _replay(v)
        if st.kind and st.episode:
            ep = st.episode
            out.append(Alert(
                st.kind, account_id, service, ep.was, v[-1], ep.level,
                start + timedelta(days=ep.start),
            ))
        was = _early(v, partial, st)
        if was is not None:
            out.append(Alert(
                "early", account_id, service, was, partial, partial,
                report_date + timedelta(days=1),
            ))
    return _sorted(out)


def apply_memory(
    alerts: list[Alert],
    facts: list[dict],
    warned_early: set[tuple[str, str]],
) -> list[Alert]:
    """Quieten alerts that readers already know about.

    facts: active facts from memory.py ({account_id, service, note,
    max_usd_per_day}). warned_early: (account_id, service) pairs the previous
    report already raised as early warnings.
    """
    out = []
    for a in alerts:
        fact = next((f for f in facts if _covers(f, a)), None)
        if fact:
            a = replace(a, kind="expected", note=fact["note"])
        elif a.kind == "new" and (a.account_id, a.service) in warned_early:
            a = replace(a, kind="ongoing")
        out.append(a)
    return _sorted(out)


def _covers(fact: dict, a: Alert) -> bool:
    limit = fact.get("max_usd_per_day")
    return (
        fact["service"] == a.service
        and fact["account_id"] in ("*", a.account_id)
        and (limit is None or a.now <= limit)
    )


def _sorted(alerts: list[Alert]) -> list[Alert]:
    return sorted(
        alerts, key=lambda a: (KIND_ORDER[a.kind], -abs(a.peak - a.was), a.service)
    )
