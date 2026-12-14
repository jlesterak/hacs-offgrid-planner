"""What actually ran, to check the load model against: per-load on-time, the furnace fit and the night profile.

- On-time: a load that names an entity ('…, seen light.accent') gets its on-seconds counted per local day from that
  entity's state, and compared with the hours its normal schedule gives (no shedding).
- Furnace: the heat node's relay on-time × the furnace's watts against the degree-hours below the balance point,
  from the same hourly temperatures the plan uses, gives the W per °C the plan should use.
- Night profile: per night hour, measured battery discharge (shunt) next to the model, averaged by local hour.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field

MAX_GAP_S = 1200.0  # longer without an update (HA down): that stretch is not covered
MIN_DAY_COVERAGE = 0.9
KEEP_DAYS = 14
CHECK_DAYS = 7
FLAG_DAYS = 3  # this many complete days in a row off by more than FLAG_SHARE (and FLAG_MIN_H) → a problem
FLAG_SHARE = 0.3
FLAG_MIN_H = 0.5
FIT_DAYS = 14
FIT_MIN_DAYS = 3
FURNACE_KEY = "__furnace__"

_SEEN = re.compile(r"[,;]?\s*\bseen\s+([a-z_]+\.[a-z0-9_]+)(?:\s*(>=|<=|>|<)\s*(-?\d+(?:\.\d+)?))?"
                   r"(\s*[,;(]?\s*unavailable\s*=\s*off\s*\)?)?", re.I)
ON_STATES = {"on", "home", "open", "playing", "connected", "heat", "heating"}
OFF_STATES = {"off", "not_home", "closed", "idle", "paused", "standby", "disconnected"}


@dataclass(frozen=True)
class Seen:
    entity_id: str
    op: str | None = None
    value: float | None = None
    # 'unavailable = off': the entity goes unavailable because the load is off (e.g. an inverter's own datalogger)
    unavailable_off: bool = False

    def is_on(self, state: str | None) -> bool | None:
        """On, off, or None when the entity can't tell (unavailable, unknown, unparsable)."""
        if state == "unavailable" and self.unavailable_off:
            return False
        if state is None or state in ("unavailable", "unknown", ""):
            return None
        if self.op is not None:
            try:
                x = float(state)
            except ValueError:
                return None
            return {">": x > self.value, ">=": x >= self.value, "<": x < self.value, "<=": x <= self.value}[self.op]
        low = state.lower()
        if low in ON_STATES:
            return True
        if low in OFF_STATES:
            return False
        try:
            return float(state) > 0
        except ValueError:
            return None


def split_seen(description: str | None) -> tuple[str, Seen | None]:
    """Take the 'seen <entity> [> N]' clause out of a load's description: (the rest, the clause)."""
    text = description or ""
    m = _SEEN.search(text)
    if not m:
        return text, None
    seen = Seen(m.group(1).lower(), m.group(2), float(m.group(3)) if m.group(3) is not None else None,
                unavailable_off=m.group(4) is not None)
    return (text[:m.start()] + text[m.end():]).strip(" ,;"), seen


@dataclass
class Tracking:
    # {key: {local date: [on seconds, covered seconds]}}; key = load name, or FURNACE_KEY
    on_time: dict[str, dict[str, list[float]]] = field(default_factory=dict)
    degree_h: dict[str, float] = field(default_factory=dict)  # {local date: °C·h below the balance point}
    # {hour start ISO (UTC): [measured W, modelled W, local hour]}, complete well-covered night hours
    night: dict[str, list[float]] = field(default_factory=dict)
    _last: dict[str, tuple[dt.datetime, bool | None]] = field(default_factory=dict, repr=False)

    # --- on-time ----------------------------------------------------------------------

    def update(self, key: str, t: dt.datetime, on: bool | None, zone) -> None:
        """The entity behind `key` is `on` from t. Counts the time since its last update (if short enough)."""
        prev = self._last.get(key)
        self._last[key] = (t, on)
        if prev is None:
            return
        t0, was_on = prev
        if was_on is None or not 0 < (t - t0).total_seconds() <= MAX_GAP_S:
            return
        a = t0
        while a < t:  # split at local midnight
            local = a.astimezone(zone)
            next_midnight = dt.datetime.combine(local.date() + dt.timedelta(days=1), dt.time(), zone)
            b = min(t, next_midnight)
            secs = (b - a).total_seconds()
            day = self.on_time.setdefault(key, {}).setdefault(local.date().isoformat(), [0.0, 0.0])
            day[0] += secs if was_on else 0.0
            day[1] += secs
            a = b

    def complete_days(self, key: str, today: dt.date, n: int, zone) -> list[tuple[dt.date, float]]:
        """The last `n` whole past days with good coverage: [(date, hours on)], oldest first."""
        out = []
        for back in range(n, 0, -1):
            day = today - dt.timedelta(days=back)
            on_s, covered = self.on_time.get(key, {}).get(day.isoformat(), (0.0, 0.0))
            if covered >= MIN_DAY_COVERAGE * _day_seconds(day, zone):
                out.append((day, on_s / 3600))
        return out

    # --- furnace ----------------------------------------------------------------------

    def note_degree_hours(self, day: dt.date, hourly_temps: list[float], balance_c: float) -> None:
        """A whole day's hourly temperatures (at least 23 hours, DST days included)."""
        if len(hourly_temps) >= 23:
            self.degree_h[day.isoformat()] = round(sum(max(0.0, balance_c - t) for t in hourly_temps), 1)

    def furnace_fit(self, today: dt.date, furnace_w: float, zone) -> tuple[float | None, int]:
        """W per °C below the balance point from the last FIT_DAYS days: (fit or None, heating days used)."""
        on = dict(self.complete_days(FURNACE_KEY, today, FIT_DAYS, zone))
        days = [d for d in on if self.degree_h.get(d.isoformat(), 0.0) > 0]
        if len(days) < FIT_MIN_DAYS:
            return None, len(days)
        dh = sum(self.degree_h[d.isoformat()] for d in days)
        return round(furnace_w * sum(on[d] for d in days) / dh, 2), len(days)

    # --- night profile ----------------------------------------------------------------

    def note_night_hour(self, hour_iso: str, measured_w: float, modelled_w: float, local_hour: int) -> None:
        self.night[hour_iso] = [round(measured_w, 1), round(modelled_w, 1), local_hour]

    def night_profile(self) -> list[dict]:
        by: dict[int, list[tuple[float, float]]] = {}
        for measured, modelled, hour in self.night.values():
            by.setdefault(int(hour), []).append((measured, modelled))
        order = sorted(by, key=lambda h: (h - 12) % 24)  # evening first, through to the morning
        return [{"hour": h, "measured_w": round(sum(m for m, _ in by[h]) / len(by[h])),
                 "modelled_w": round(sum(x for _, x in by[h]) / len(by[h])), "nights": len(by[h])} for h in order]

    # --- housekeeping -------------------------------------------------------------------

    def prune(self, today: dt.date) -> None:
        cut = (today - dt.timedelta(days=KEEP_DAYS + 1)).isoformat()
        self.on_time = {k: {d: v for d, v in days.items() if d >= cut} for k, days in self.on_time.items()}
        self.degree_h = {d: v for d, v in self.degree_h.items() if d >= cut}
        self.night = {k: v for k, v in self.night.items() if k >= cut}

    def to_dict(self) -> dict:
        return {"on_time": self.on_time, "degree_h": self.degree_h, "night": self.night}

    @classmethod
    def from_dict(cls, data: dict | None) -> Tracking:
        data = data or {}
        return cls(on_time=data.get("on_time", {}), degree_h=data.get("degree_h", {}), night=data.get("night", {}))


def _day_seconds(day: dt.date, zone) -> float:
    a = dt.datetime.combine(day, dt.time(), zone)
    b = dt.datetime.combine(day + dt.timedelta(days=1), dt.time(), zone)
    return (b - a).total_seconds()


def schedule_check(actual: list[tuple[dt.date, float]], modelled: dict[dt.date, float]) -> dict | None:
    """Compare a load's actual hours with its modelled hours over complete days. None without data."""
    rows = [(d, h, modelled[d]) for d, h in actual if d in modelled]
    if not rows:
        return None
    n = len(rows)
    last = rows[-FLAG_DAYS:]
    off = len(last) == FLAG_DAYS and all(abs(h - m) > max(FLAG_SHARE * m, FLAG_MIN_H) for _, h, m in last)
    return {"days": n, "actual_h": round(sum(h for _, h, _ in rows) / n, 1),
            "modelled_h": round(sum(m for _, _, m in rows) / n, 1),
            "yesterday_h": round(rows[-1][1], 1), "yesterday_modelled_h": round(rows[-1][2], 1),
            "yesterday": rows[-1][0].isoformat(), "off": off}
