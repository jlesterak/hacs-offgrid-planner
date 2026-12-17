"""Load model: an always-on base, a list of loads with normal schedules, and ordered shed steps.

Loads (one to-do item each; the description holds the numbers):
    "40 W, 24/7, needs inverter"                  NAS, always on, AC
    "1200 W, 0.3 h/day in 7-10, needs inverter"   espresso: 0.3 h spread over 07–10
    "60 W, 8-17 weekdays, 10-22 weekends"          different hours on weekends
    "35 W idle, 24/7, supply"                      the inverter itself: other loads that
                                                   "need inverter" only run while it is on
    "6 W, 24/7, DC, essential"                     never shed
    "900 W, 1 h/day in 12-15, mon wed fri"         named days ("mon-fri" ranges work too)
    "900 W, 1 h in 12-15, every other day"         also "every 3 days", "2 times a week", "3 h/week":
                                                   averaged over all days (the planner can't know which)
    "1180 W measured, …"                           learned at the battery: losses already included
    "35 W idle, 24/7, supply, 7-21 unless full"   outside 07–21 only on a night after a full charge: the
                                                   evening of a day the battery reached 100 % and the
                                                   morning after (the planner decides which nights)
    "61 W, 7-21, seen binary_sensor.laptop"        an entity that shows when it really runs ('seen
                                                   sensor.inverter_v > 100' for a number): only checked
                                                   against the schedule, never changes the plan
A checked-off load is not in use at all.

Shed steps (ordered, top first; one to-do item each). Each step cuts one load down to a schedule:
    "NAS: 18-22"      "Starlink + router: 8-17 weekdays"      "Inverter: off"
or scales it while it runs: "Indoor lights: 55 %" (the load draws 55 % of its watts; HA does the dimming).
Steps apply cumulatively from the top; for the same load the most restrictive schedule wins
(a load runs only when its normal schedule and every applied step allow it). Cutting the supply
(inverter) also stops every load that needs it outside the remaining hours.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field, replace
from functools import cached_property
from zoneinfo import ZoneInfo

from .tracking import Seen, split_seen
from .weather import WeatherPeriod

# A shed state: an int applies the first N active steps; a set holds the applied steps' indices (0-based), for
# plans that gave earlier steps back.
Applied = int | frozenset[int]

DAY_WORDS = {"daily": "daily", "every day": "daily", "weekdays": "weekdays", "weekday": "weekdays",
             "weekends": "weekends", "weekend": "weekends"}


DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_DAY = r"(mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:r(?:s(?:day)?)?)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?)s?"
_DAY_RANGE = re.compile(rf"\b{_DAY}\s*-\s*{_DAY}\b", re.I)
_DAY_NAME = re.compile(rf"\b{_DAY}\b", re.I)


def _named_days(text: str) -> str | None:
    """'mon wed fri', 'Mondays and Thursdays', 'mon-fri', 'fri-sun' → canonical 'mon wed fri' (Monday first)."""
    found: set[int] = set()
    for a, b in _DAY_RANGE.findall(text):
        i, j = DAY_NAMES.index(a[:3].lower()), DAY_NAMES.index(b[:3].lower())
        found.update(range(i, j + 1) if i <= j else [*range(i, 7), *range(0, j + 1)])
    for d in _DAY_NAME.findall(_DAY_RANGE.sub("", text)):
        found.add(DAY_NAMES.index(d[:3].lower()))
    return " ".join(DAY_NAMES[i] for i in sorted(found)) or None


def _day_matches(days: str, local: dt.datetime) -> bool:
    if days == "weekdays":
        return local.weekday() < 5
    if days == "weekends":
        return local.weekday() >= 5
    if days == "daily":
        return True
    return DAY_NAMES[local.weekday()] in days.split()


@dataclass(frozen=True)
class Rule:
    days: str = "daily"
    window: tuple[float, float] | None = None  # local [start, end) hours, may wrap midnight; None = all day
    off: bool = False

    def hours(self) -> float:
        if self.off:
            return 0.0
        if self.window is None:
            return 24.0
        a, b = self.window
        return (b - a) % 24 or 24.0

    def covers(self, h: float) -> bool:
        if self.window is None:
            return True
        a, b = self.window
        return a <= h < b if a < b else (h >= a or h < b)


@dataclass(frozen=True)
class Schedule:
    """Empty rules = always on. Otherwise on only when a matching on-rule covers the time and no
    matching off-rule exists."""

    rules: tuple[Rule, ...] = ()

    @classmethod
    def always(cls) -> Schedule:
        return cls(())

    @classmethod
    def never(cls) -> Schedule:
        return cls((Rule(off=True),))

    def active(self, local: dt.datetime) -> bool:
        if not self.rules:
            return True
        matching = [r for r in self.rules if _day_matches(r.days, local)]
        if any(r.off for r in matching):
            return False
        h = local.hour + local.minute / 60
        return any(r.covers(h) for r in matching)

    def hours_on(self, local: dt.datetime) -> float:
        """Scheduled hours on this local day (for spreading an hours-per-day duty over the window)."""
        if not self.rules:
            return 24.0
        matching = [r for r in self.rules if _day_matches(r.days, local)]
        if any(r.off for r in matching):
            return 0.0
        return min(24.0, sum(r.hours() for r in matching))

    def describe(self) -> str:
        if not self.rules:
            return "24/7"
        parts = []
        for r in self.rules:
            if r.off:
                parts.append("off" if r.days == "daily" else f"off {r.days}")
            elif r.window is None:
                parts.append("24/7" if r.days == "daily" else r.days)
            else:
                win = f"{_fmt(r.window[0])}-{_fmt(r.window[1])}"
                parts.append(win if r.days == "daily" else f"{win} {r.days}")
        return ", ".join(parts)


def _fmt(h: float) -> str:
    return f"{int(h)}" if h == int(h) else f"{int(h)}:{round((h - int(h)) * 60):02d}"


@dataclass(frozen=True)
class Load:
    name: str
    watts: float  # while running; at the appliance unless battery_side
    hours_per_day: float | None = None  # duty within the scheduled hours; None = runs whenever scheduled
    schedule: Schedule = field(default_factory=Schedule.always)
    needs_inverter: bool = True
    supply: bool = False  # this is the inverter: watts = its own idle draw while on
    essential: bool = False
    in_use: bool = True
    battery_side: bool = False  # learned at the battery: inverter losses already included
    every_days: float = 1.0  # runs one day in this many ('every other day' = 2); energy averaged over all days
    # '7-21 unless full': on a night that follows no full charge the load is also held to this schedule.
    unless_full: Schedule | None = None
    schedule_given: bool = True  # False: watts only, no hours or schedule, so it counts as 24/7
    seen: Seen | None = None  # an entity that shows when it actually runs (for the schedule check only)
    note: str | None = None  # text the parser could not use, reported as a problem instead of dropped silently

    def describe(self) -> str:
        when = self.schedule.describe()
        if self.unless_full is not None:
            when += f", {self.unless_full.describe()} unless full"
        return when if self.every_days == 1 else f"{when}, every {self.every_days:g} days"


@dataclass(frozen=True)
class ShedStep:
    label: str
    load_name: str
    schedule: Schedule
    enabled: bool = True
    scale: float | None = None  # 'Load: 55 %': the load runs at this share of its watts instead of being cut


@dataclass(frozen=True)
class BaseLoad:
    """Loads that always run and aren't on the list, measured at the battery (shunt)."""

    baseline_w: float = 43.0  # night baseline, inverter off, 2026-09-14/16
    fridge_w: float = 27.0  # average (compressor duty)
    # Furnace blower: average W per °C of outdoor temperature below the balance point. Fitted from
    # furnace runs on the 2026-09-14/16 nights (mild, ~10–12 °C): ~1.2–1.4. Refit in winter.
    heat_w_per_degc: float = 1.3
    heat_balance_c: float = 15.0

    def heat_w(self, temp_c: float) -> float:
        return self.heat_w_per_degc * max(0.0, self.heat_balance_c - temp_c)

    def mean_w(self, temp_c: float) -> float:
        return self.baseline_w + self.fridge_w + self.heat_w(temp_c)


# Loads list names that are already part of the base load. A listed fridge or furnace replaces the base's own term,
# so it counts once. The baseline is one measured lump, so a listed baseline item can only be flagged: check it off,
# or refit the baseline ("Set baseline from last night" subtracts whatever the list already models).
_BASE_PARTS = (
    ("fridge", re.compile(r"\b(fridge|refrigerator)\b", re.I)),
    ("furnace", re.compile(r"\bfurnace\b", re.I)),
    ("baseline", re.compile(r"\b(pi|picebox|raspberry|wled|toilet|bms|shunt)\b", re.I)),
)


def base_part(name: str) -> str | None:
    """Which part of the base load a Loads item's name duplicates, if any."""
    return next((part for part, rx in _BASE_PARTS if rx.search(name)), None)


@dataclass(frozen=True)
class LoadModel:
    base: BaseLoad
    loads: tuple[Load, ...] = ()
    steps: tuple[ShedStep, ...] = ()
    tz: str = "UTC"
    inverter_efficiency: float = 0.9

    def _load(self, name: str) -> Load | None:
        return next((ld for ld in self.loads if ld.name.casefold() == name.casefold()), None)

    def supply(self) -> Load | None:
        return next((ld for ld in self.loads if ld.supply), None)

    def _listed_base_parts(self) -> dict[str, str]:
        """In-use listed loads that duplicate a base part: part → load name (first one wins)."""
        out: dict[str, str] = {}
        for ld in self.loads:
            if ld.in_use and (part := base_part(ld.name)):
                out.setdefault(part, ld.name)
        return out

    @cached_property
    def effective_base(self) -> BaseLoad:
        """The base load with any part the Loads list also carries (fridge, furnace) taken out, so each watt counts
        once."""
        listed = self._listed_base_parts()
        base = self.base
        if "fridge" in listed:
            base = replace(base, fridge_w=0.0)
        if "furnace" in listed:
            base = replace(base, heat_w_per_degc=0.0)
        return base

    def _base_overlap_problems(self) -> list[str]:
        out = []
        for part, name in self._listed_base_parts().items():
            if part == "fridge":
                out.append(f"Load '{name}' is the fridge, which the base load also carries "
                           f"({self.base.fridge_w:g} W average): the listed one is used and the base fridge dropped.")
            elif part == "furnace":
                out.append(f"Load '{name}' is the furnace, which the base load also models from outdoor "
                           f"temperature: the listed one is used and the base furnace fit dropped.")
            else:
                out.append(f"Load '{name}' looks like part of the always-on baseline ({self.base.baseline_w:g} W: "
                           f"Pi, WLED controllers, toilet fan, BMS/shunt), so it is counted twice. Check it off, or "
                           f"press 'Set baseline from last night' after a typical night.")
        return out

    def problems(self) -> list[str]:
        out = []
        for st in self.steps:
            if st.enabled and self._load(st.load_name) is None:
                out.append(f"Shed step '{st.label}': no load named '{st.load_name}'")
        if sum(1 for ld in self.loads if ld.supply) > 1:
            out.append("More than one load is marked 'supply'; only the first is used")
        for ld in self.loads:
            if ld.in_use and not ld.schedule_given:
                out.append(f"Load '{ld.name}': no hours or schedule, so it counts as 24/7 "
                           f"({ld.watts * 24 / 1000:.2f} kWh/day). Add '24/7' or its hours (e.g. '2 h/day in 8-20').")
        out += [f"Load '{ld.name}': {ld.note}" for ld in self.loads if ld.in_use and ld.note]
        out += self._base_overlap_problems()
        out += self._duty_outside_supply()
        return out

    def _duty_outside_supply(self) -> list[str]:
        """A duty load ('0.1 h/day in 7-10') is spread evenly over its window, so any part of the window where the
        inverter is off silently drops that share of its energy. Checked over one week in 15-minute steps."""
        supply = self.supply()
        if supply is None or not supply.in_use:
            return []
        monday = dt.datetime(2026, 1, 5, tzinfo=ZoneInfo(self.tz))
        times = [monday + dt.timedelta(minutes=15 * i) for i in range(7 * 96)]
        out = []
        for ld in self.loads:
            if not ld.in_use or ld.supply or not ld.needs_inverter or ld.hours_per_day is None:
                continue
            window = [t for t in times if ld.schedule.active(t)]
            lost = sum(1 for t in window if not supply.schedule.active(t))
            if window and lost:
                share = f"{lost / len(window):.0%}"
                out.append(f"Load '{ld.name}': {share} of its window ({ld.schedule.describe()}) falls outside the "
                           f"{supply.name}'s hours ({supply.schedule.describe()}), so {share} of its "
                           f"{ld.hours_per_day:g} h/day is left out of the plan. Move the window inside "
                           f"the {supply.name}'s hours.")
        return out

    def active_steps(self) -> list[ShedStep]:
        """Steps the planner may apply, in order: enabled, pointing at an in-use, non-essential load."""
        out = []
        for st in self.steps:
            ld = self._load(st.load_name)
            if st.enabled and ld is not None and ld.in_use and not ld.essential:
                out.append(st)
        return out

    def applied_steps(self, applied: Applied) -> list[ShedStep]:
        """The active steps a shed state applies: an int is the first N, a set holds step indices (0-based)."""
        steps = self.active_steps()
        if isinstance(applied, int):
            return steps[:applied]
        return [st for i, st in enumerate(steps) if i in applied]

    def _limits(self, applied: Applied) -> dict[str, list[Schedule | float]]:
        """Load name → the applied steps' schedules, and scales (floats) for '55 %' steps."""
        return self._limits_of(self.applied_steps(applied))

    @staticmethod
    def _limits_of(steps: list[ShedStep]) -> dict[str, list[Schedule | float]]:
        limits: dict[str, list[Schedule | float]] = {}
        for st in steps:
            limits.setdefault(st.load_name.casefold(), []).append(st.schedule if st.scale is None else st.scale)
        return limits

    @property
    def has_night_rule(self) -> bool:
        return any(ld.in_use and ld.unless_full is not None for ld in self.loads)

    def night_rule_on(self, local: dt.datetime, level: Applied = 0) -> bool | None:
        """Whether the 'unless full' loads run at this time on an earned night with `level` steps applied.
        None when the rule makes no difference at this time (inside their 'unless full' hours)."""
        ruled = [ld for ld in self.loads if ld.in_use and ld.unless_full is not None
                 and ld.schedule.active(local) and not ld.unless_full.active(local)]
        if not ruled:
            return None
        running = self.power_w(local, 0.0, level)[1]
        return all(ld.name in running for ld in ruled)

    def _on(self, ld: Load, local: dt.datetime, limits: dict[str, list[Schedule | float]], supply_on: bool,
            limited: bool = False) -> bool:
        if not ld.in_use or not ld.schedule.active(local):
            return False
        if limited and ld.unless_full is not None and not ld.unless_full.active(local):
            return False
        if any(isinstance(s, Schedule) and not s.active(local) for s in limits.get(ld.name.casefold(), ())):
            return False
        return supply_on or not ld.needs_inverter or ld.supply

    def power_w(self, local: dt.datetime, temp_c: float, level: Applied = 0,
                limits: dict[str, list[Schedule | float]] | None = None,
                limited: bool = False) -> tuple[float, set[str]]:
        """Battery-side power at a local time with the first `level` steps applied, and the loads running.
        `limited`: this time belongs to a night without a full charge ('unless full' schedules apply)."""
        limits = self._limits(level) if limits is None else limits
        supply = self.supply()
        supply_on = supply is None or self._on(supply, local, limits, True, limited)
        total, running = self.effective_base.mean_w(temp_c), set()
        for ld in self.loads:
            if not self._on(ld, local, limits, supply_on, limited):
                continue
            running.add(ld.name)
            if ld.supply:
                total += ld.watts
                continue
            w = ld.watts
            for s in limits.get(ld.name.casefold(), ()):
                if not isinstance(s, Schedule):
                    w *= s
            if ld.hours_per_day is not None:
                sched_h = ld.schedule.hours_on(local)
                w *= min(1.0, ld.hours_per_day / sched_h) if sched_h > 0 else 0.0
            if ld.needs_inverter and not ld.battery_side:
                w /= self.inverter_efficiency
            total += w / ld.every_days
        return total, running

    def modelled_hours(self, name: str, day: dt.date, earned) -> float:
        """Hours a load runs on a local day under its normal schedule (no shedding), in 15-minute steps.
        A duty load ('2 h in 12-17') counts its duty share. earned(date): the night that began that evening
        followed a full charge (for 'unless full' loads)."""
        ld = self._load(name)
        if ld is None or not ld.in_use:
            return 0.0
        zone = ZoneInfo(self.tz)
        supply = self.supply()
        # Step in real time (UTC), so a 23 h or 25 h DST day counts its real length.
        t = dt.datetime.combine(day, dt.time(), zone).astimezone(dt.UTC)
        end = dt.datetime.combine(day + dt.timedelta(days=1), dt.time(), zone).astimezone(dt.UTC)
        total = 0.0
        while t < end:
            local = (t + dt.timedelta(minutes=7.5)).astimezone(zone)
            limited = not earned((local - dt.timedelta(hours=12)).date())
            supply_on = supply is None or self._on(supply, local, {}, True, limited)
            if self._on(ld, local, {}, supply_on, limited):
                share = 1.0
                if ld.hours_per_day is not None and not ld.supply:
                    sched_h = ld.schedule.hours_on(local)
                    share = min(1.0, ld.hours_per_day / sched_h) if sched_h > 0 else 0.0
                total += 0.25 * share / ld.every_days
            t += dt.timedelta(minutes=15)
        return round(total, 2)

    def series(self, periods: list[WeatherPeriod], shed_level: Applied = 0,
               limited: list[bool] | None = None) -> list[float]:
        zone = ZoneInfo(self.tz)
        limits = self._limits(shed_level)
        limited = limited or [False] * len(periods)
        return [self.power_w((p.start + dt.timedelta(hours=p.hours / 2)).astimezone(zone), p.temp_c,
                             limits=limits, limited=lim)[0] for p, lim in zip(periods, limited, strict=True)]

    def always_on(self, periods: list[WeatherPeriod]) -> list[dict]:
        """What never gets shed, for display: the base load parts (furnace averaged over the periods) and
        essential listed loads. Watts as entered, before inverter losses."""
        base = self.effective_base
        hours = sum(p.hours for p in periods)
        heat = sum(base.heat_w(p.temp_c) * p.hours for p in periods) / hours if hours else 0.0
        rows = [{"name": "Baseline (everything not listed)", "watts": round(base.baseline_w), "when": "24/7"},
                {"name": "Fridge (average)", "watts": round(base.fridge_w), "when": "24/7"},
                {"name": "Furnace blower (next 24 h average)", "watts": round(heat), "when": "by temperature"}]
        rows += [{"name": ld.name, "watts": round(ld.watts), "when": ld.describe()}
                 for ld in self.loads if ld.essential and ld.in_use]
        return rows

    def step_effects(self, periods: list[WeatherPeriod], level: Applied,
                     limited: list[bool] | None = None) -> list[dict]:
        """For each applied step, in list order: energy saved over the periods and other loads it also cuts."""
        zone = ZoneInfo(self.tz)
        steps = self.applied_steps(level)
        limited = limited or [False] * len(periods)
        locals_ = [((p.start + dt.timedelta(hours=p.hours / 2)).astimezone(zone), p) for p in periods]
        prev = [self.power_w(t, p.temp_c, limits={}, limited=lim) for (t, p), lim in zip(locals_, limited, strict=True)]
        out = []
        for i, st in enumerate(steps, start=1):
            limits = self._limits_of(steps[:i])
            cur = [self.power_w(t, p.temp_c, limits=limits, limited=lim)
                   for (t, p), lim in zip(locals_, limited, strict=True)]
            saved = sum((a[0] - b[0]) * p.hours for a, b, (_, p) in zip(prev, cur, locals_, strict=True))
            target = self._load(st.load_name)
            also = sorted({name for a, b in zip(prev, cur, strict=True) for name in a[1] - b[1]} - {target.name})
            out.append({"step": st.label, "saved_wh": saved, "also_cuts": also})
            prev = cur
        return out


# --- parsing to-do items ------------------------------------------------------------

_W = re.compile(r"(\d+(?:\.\d+)?)\s*w\b", re.I)
_H = re.compile(r"(\d+(?:\.\d+)?)\s*h(?:ours?|rs?)?\s*(?:(?:/|per|a)\s*(day|week|wk))?\b", re.I)
_EVERY = re.compile(r"\bevery\s+(other|second|third|\d+(?:\.\d+)?)(?:st|nd|rd|th)?\s+days?\b", re.I)
_TIMES = re.compile(r"\b(once|twice|\d+(?:\.\d+)?)\s*(?:times|x|×)?\s*(?:a|per|/)\s*(week|wk|month)\b", re.I)
_WIN = re.compile(r"(?<![\d.])(\d{1,2}(?::\d{2})?)\s*-\s*(\d{1,2}(?::\d{2})?)(?![\d.])")
_ARROW = re.compile(r"\s*(?:→|->|=>|:)\s*")


def _hour(s: str) -> float:
    if ":" in s:
        h, m = s.split(":")
        return int(h) + int(m) / 60
    return float(s)


def parse_schedule(text: str) -> Schedule:
    """Parse schedule phrases such as '24/7', 'off', '8-17 weekdays, 10-22 weekends', 'weekends'.

    Legacy form '8-17, weekdays' (day word in its own segment) applies the days to the window.
    Segments without schedule information (watts, tags) are ignored.
    """
    rules: list[Rule] = []
    bare_days: list[str] = []
    for seg in re.split(r"[,;]", text):
        low = seg.strip().lower()
        if not low:
            continue
        days = next((v for k, v in DAY_WORDS.items() if re.search(rf"\b{k}\b", low)), None) or _named_days(low)
        win = _WIN.search(_H.sub("", _W.sub("", low)))
        if re.search(r"24/7|\balways\b|\ball day\b", low):
            rules.append(Rule(days or "daily"))
        elif re.search(r"\boff\b|\bnever\b", low):
            rules.append(Rule(days or "daily", off=True))
        elif win:
            rules.append(Rule(days or "daily", (_hour(win.group(1)), _hour(win.group(2)))))
        elif days:
            bare_days.append(days)
    if bare_days:
        windowed_daily = [r for r in rules if r.days == "daily" and r.window is not None and not r.off]
        if windowed_daily and len(bare_days) == 1:
            rules = [Rule(bare_days[0], r.window) if r in windowed_daily else r for r in rules]
        else:
            rules += [Rule(d) for d in bare_days]
    if len(rules) == 1 and rules[0] == Rule():
        return Schedule.always()
    return Schedule(tuple(rules))


def _every_days(text: str) -> float:
    """'every other day' → 2, 'every 3 days' → 3, 'twice a week' → 3.5, '1 time per month' → 30."""
    if m := _EVERY.search(text):
        n = {"other": 2.0, "second": 2.0, "third": 3.0}.get(m.group(1).lower()) or float(m.group(1))
        return max(1.0, n)
    if m := _TIMES.search(text):
        n = {"once": 1.0, "twice": 2.0}.get(m.group(1).lower()) or float(m.group(1))
        period = 30.0 if m.group(2).lower() == "month" else 7.0
        return max(1.0, period / n) if n > 0 else 1.0
    return 1.0


def parse_load(summary: str, description: str | None, completed: bool = False) -> Load | None:
    """Parse one Loads item. Returns None when no wattage is given."""
    text, seen = split_seen(description)
    w = _W.search(text)
    if not w:
        return None
    # '7-21 unless full' is its own schedule; keep it out of the load's normal one.
    unless_full = None
    note = None
    # A comma before it ('7-21, unless full') still means the same thing.
    plain_text = re.sub(r"\s*[,;]\s*(?=unless\s+full\b)", " ", re.sub(r"\(.*?\)", "", text), flags=re.I)
    segments = re.split(r"([,;])", plain_text)
    for i, seg in enumerate(segments):
        if re.search(r"\bunless\s+full\b", seg, re.I):
            parsed = parse_schedule(seg)
            unless_full = parsed if parsed.rules else Schedule.never()
            dropped = _H.search(seg) or re.search(r"\b(every|twice|times?)\b", seg, re.I)
            if dropped:
                # Only hours work here ('9-10 unless full'); a duty or frequency used to vanish (2026-12-16, NAS).
                note = (f"'{dropped.group(0).strip()}' in an 'unless full' clause is ignored: give hours instead, "
                        f"e.g. '9-10 unless full'")
            segments[i] = ""
            text = "".join(segments)
            break
    low = text.lower()
    h = _H.search(_W.sub("", text))
    hours = float(h.group(1)) if h else None
    if hours is not None and h.group(2) and h.group(2).lower() in ("week", "wk"):
        hours /= 7  # '3 h/week' = spread over every day
    is_supply = bool(re.search(r"\bsupply\b", low))
    needs = not is_supply and not re.search(r"\bdc\b", low)
    plain = re.sub(r"\(.*?\)", "", text)
    schedule = parse_schedule(plain)
    return Load(
        name=summary.strip(),
        watts=float(w.group(1)),
        hours_per_day=hours if hours is not None and hours < 24 else None,
        schedule=schedule,
        schedule_given=bool(schedule.rules or hours is not None or unless_full is not None
                            or re.search(r"24/7|\balways\b|\ball day\b", plain, re.I)),
        needs_inverter=needs,
        supply=is_supply,
        essential=bool(re.search(r"\b(essential|never shed|keep)\b", low)),
        in_use=not completed,
        battery_side=bool(re.search(r"\bmeasured\b", low)),
        every_days=_every_days(re.sub(r"\(.*?\)", "", low)),  # notes in brackets don't count
        unless_full=unless_full,
        seen=seen,
        note=note,
    )


def parse_step(summary: str, description: str | None, completed: bool = False) -> ShedStep | None:
    """Parse one Shed steps item: description 'Load name: schedule', or summary 'Load name → schedule'."""
    for text in (description, summary):
        if not text:
            continue
        parts = _ARROW.split(text.strip(), maxsplit=1)
        if len(parts) == 2 and parts[0] and parts[1]:
            if pct := re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*%\s*", re.sub(r"\(.*?\)", "", parts[1])):
                return ShedStep(label=summary.strip(), load_name=parts[0].strip(), schedule=Schedule.always(),
                                enabled=not completed, scale=min(1.0, float(pct.group(1)) / 100))
            return ShedStep(label=summary.strip(), load_name=parts[0].strip(),
                            schedule=parse_schedule(re.sub(r"\(.*?\)", "", parts[1])), enabled=not completed)
    return None
