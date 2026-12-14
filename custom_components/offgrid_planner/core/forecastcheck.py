"""Score the SOC forecast against the measured SOC, to see whether a scenario runs too dark or too bright.

Once a day (the first plan after noon, local) each scenario's predicted lowest and highest SOC for the next
days is recorded. The measured SOC's daily low and high are kept as they happen. For each whole day that has
both, the error is predicted − measured, per scenario and lead (1 = the day after the forecast was made).

The prediction is the "no action" run: what the plan expects if nothing is shed. Shedding you actually did,
generator runs and tilting make the measured day brighter than that, so read a dark bias with that in mind.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

ISSUE_HOUR = 12  # record the first plan at or after this local hour
KEEP_DAYS = 35
LEADS = (1, 2)


@dataclass
class ForecastCheck:
    # {issue date: {scenario: {target date: [min_soc, max_soc]}}}, ISO dates
    issued: dict[str, dict[str, dict[str, list[float]]]] = field(default_factory=dict)
    # {local date: [min_soc, max_soc]} as measured
    actual: dict[str, list[float]] = field(default_factory=dict)

    def note_soc(self, day: dt.date, soc: float) -> bool:
        """Fold a measured SOC into its day's low/high. True when that changed something (worth saving)."""
        key = day.isoformat()
        lo_hi = self.actual.get(key)
        if lo_hi is None:
            self.actual[key] = [soc, soc]
            return True
        if soc < lo_hi[0] or soc > lo_hi[1]:
            self.actual[key] = [min(lo_hi[0], soc), max(lo_hi[1], soc)]
            return True
        return False

    def record(self, now_local: dt.datetime, by_scenario: dict[str, dict[dt.date, tuple[float, float]]]) -> bool:
        """Record today's forecast once, at or after ISSUE_HOUR. by_scenario: {name: {date: (min, max)}}."""
        today = now_local.date()
        key = today.isoformat()
        if now_local.hour < ISSUE_HOUR or key in self.issued:
            return False
        self.issued[key] = {name: {d.isoformat(): [round(lo, 1), round(hi, 1)] for d, (lo, hi) in days.items()
                                   if d > today}
                            for name, days in by_scenario.items()}
        self.prune(today)
        return True

    def prune(self, today: dt.date) -> None:
        cut = (today - dt.timedelta(days=KEEP_DAYS)).isoformat()
        self.issued = {k: v for k, v in self.issued.items() if k >= cut}
        self.actual = {k: v for k, v in self.actual.items() if k >= cut}

    def score(self, today: dt.date) -> dict[str, dict[str, dict[str, float | int]]]:
        """{scenario: {"lead_1": {days, min_bias, min_mae, max_bias, below}}}; whole past days only.

        min_bias: mean (predicted − measured) lowest SOC, points; negative = the forecast runs too dark.
        below: share of days the measured low fell under the predicted low (for a 10 % bad week, ~0.1 if
        calibrated; near 0 = too gloomy).
        """
        rows: dict[tuple[str, int], list[tuple[float, float, float, float]]] = {}
        for issue, scenarios in self.issued.items():
            issue_d = dt.date.fromisoformat(issue)
            for name, days in scenarios.items():
                for target, (p_lo, p_hi) in days.items():
                    lead = (dt.date.fromisoformat(target) - issue_d).days
                    if lead not in LEADS or target >= today.isoformat() or target not in self.actual:
                        continue
                    a_lo, a_hi = self.actual[target]
                    rows.setdefault((name, lead), []).append((p_lo, a_lo, p_hi, a_hi))
        out: dict[str, dict[str, dict[str, float | int]]] = {}
        for (name, lead), r in sorted(rows.items()):
            n = len(r)
            out.setdefault(name, {})[f"lead_{lead}"] = {
                "days": n,
                "min_bias": round(sum(p - a for p, a, _, _ in r) / n, 1),
                "min_mae": round(sum(abs(p - a) for p, a, _, _ in r) / n, 1),
                "max_bias": round(sum(p - a for _, _, p, a in r) / n, 1),
                "below": round(sum(a < p for p, a, _, _ in r) / n, 2),
            }
        return out

    def to_dict(self) -> dict:
        return {"issued": self.issued, "actual": self.actual}

    @classmethod
    def from_dict(cls, data: dict | None) -> ForecastCheck:
        data = data or {}
        return cls(issued=data.get("issued", {}), actual=data.get("actual", {}))


def day_extremes(starts: list[dt.datetime], soc: list[float], zone) -> dict[dt.date, tuple[float, float]]:
    """Per local day: (lowest, highest) SOC of a simulation (SOC at the end of each hourly period)."""
    out: dict[dt.date, tuple[float, float]] = {}
    for start, x in zip(starts, soc, strict=True):
        day = (start + dt.timedelta(minutes=30)).astimezone(zone).date()
        lo, hi = out.get(day, (x, x))
        out[day] = (min(lo, x), max(hi, x))
    return out
