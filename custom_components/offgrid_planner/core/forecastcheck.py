"""Score the daily energy forecast against the battery, to see whether a scenario runs too dark or too bright.

Once a day (the first plan after noon, local) each scenario's predicted net energy for the next days is
recorded: solar minus load, no shedding (the "no action" run), in Wh. The measured net for a day is the SOC
change from its first to its last reading times the battery capacity. For each whole day that has both, the
error is predicted − measured, per scenario and lead (1 = the day after the forecast was made).

Net energy rather than the lowest SOC: a gloomy forecast pins the simulated SOC at 0 % and then says nothing
about how far off it is. Shedding you actually did, generator runs and tilting make the measured day brighter
than the no-action forecast; a full battery (solar curtailed) makes it look darker. Read the bias with that in mind.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

ISSUE_HOUR = 12  # record the first plan at or after this local hour
KEEP_DAYS = 35
LEADS = (1, 2)
FORMAT = 2  # stored data of another format is dropped (1: daily SOC low/high, 2026-12-14 only)


@dataclass
class ForecastCheck:
    # {issue date: {scenario: {target date: net Wh}}}, ISO dates
    issued: dict[str, dict[str, dict[str, float]]] = field(default_factory=dict)
    # {local date: [first SOC, last SOC]} as measured
    actual: dict[str, list[float]] = field(default_factory=dict)

    def note_soc(self, day: dt.date, soc: float) -> bool:
        """Fold a measured SOC into its day: the first reading stays, the last moves. True when it changed."""
        key = day.isoformat()
        seen = self.actual.get(key)
        if seen is None:
            self.actual[key] = [soc, soc]
            return True
        if seen[1] != soc:
            seen[1] = soc
            return True
        return False

    def record(self, now_local: dt.datetime, by_scenario: dict[str, dict[dt.date, float]]) -> bool:
        """Record today's forecast once, at or after ISSUE_HOUR. by_scenario: {name: {date: net Wh}}."""
        today = now_local.date()
        key = today.isoformat()
        if now_local.hour < ISSUE_HOUR or key in self.issued:
            return False
        self.issued[key] = {name: {d.isoformat(): round(wh) for d, wh in days.items() if d > today}
                            for name, days in by_scenario.items()}
        self.prune(today)
        return True

    def prune(self, today: dt.date) -> None:
        cut = (today - dt.timedelta(days=KEEP_DAYS)).isoformat()
        self.issued = {k: v for k, v in self.issued.items() if k >= cut}
        self.actual = {k: v for k, v in self.actual.items() if k >= cut}

    def score(self, today: dt.date, capacity_wh: float) -> dict[str, dict[str, dict[str, float | int]]]:
        """{scenario: {"lead_1": {days, bias_wh, mae_wh, below}}}; whole past days only.

        bias_wh: mean (predicted − measured) net Wh per day; negative = the forecast runs too dark.
        below: share of days the measured net came out lower than forecast (for a 10 % bad week, ~0.1 if
        calibrated; near 0 = too gloomy).
        """
        rows: dict[tuple[str, int], list[tuple[float, float]]] = {}
        for issue, scenarios in self.issued.items():
            issue_d = dt.date.fromisoformat(issue)
            for name, days in scenarios.items():
                for target, predicted in days.items():
                    lead = (dt.date.fromisoformat(target) - issue_d).days
                    if lead not in LEADS or target >= today.isoformat() or target not in self.actual:
                        continue
                    first, last = self.actual[target]
                    rows.setdefault((name, lead), []).append((predicted, (last - first) / 100 * capacity_wh))
        out: dict[str, dict[str, dict[str, float | int]]] = {}
        for (name, lead), r in sorted(rows.items()):
            n = len(r)
            out.setdefault(name, {})[f"lead_{lead}"] = {
                "days": n,
                "bias_wh": round(sum(p - a for p, a in r) / n),
                "mae_wh": round(sum(abs(p - a) for p, a in r) / n),
                "below": round(sum(a < p for p, a in r) / n, 2),
            }
        return out

    def to_dict(self) -> dict:
        return {"format": FORMAT, "issued": self.issued, "actual": self.actual}

    @classmethod
    def from_dict(cls, data: dict | None) -> ForecastCheck:
        data = data or {}
        if data.get("format") != FORMAT:
            return cls()
        return cls(issued=data.get("issued", {}), actual=data.get("actual", {}))


def day_net_wh(starts: list[dt.datetime], pv_w: list[float], load_w: list[float], zone) -> dict[dt.date, float]:
    """Per local day: solar minus load (hourly periods, W → Wh)."""
    out: dict[dt.date, float] = {}
    for start, pv, load in zip(starts, pv_w, load_w, strict=True):
        day = (start + dt.timedelta(minutes=30)).astimezone(zone).date()
        out[day] = out.get(day, 0.0) + pv - load
    return out
