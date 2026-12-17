"""Coordinator: keeps a cached forecast, reads SOC and the shed list, and replans."""
from __future__ import annotations

import asyncio
import logging
import math
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    AIR_LOOKAHEAD,
    CONF_BASELINE_W,
    CONF_BATTERY_POWER,
    CONF_CAPACITY_WH,
    CONF_ENSEMBLE,
    CONF_FRIDGE_W,
    CONF_GEN_CHARGE_W,
    CONF_GEN_END,
    CONF_GEN_START,
    CONF_GENERATOR,
    CONF_FURNACE_ENTITY,
    CONF_FURNACE_W,
    CONF_HEAT_W_PER_DEGC,
    CONF_JACK_WH,
    CONF_PV_POWER,
    CONF_RATED_W,
    CONF_SOC_ENTITY,
    CONF_SYSTEM_FACTOR,
    CONF_TILT_AZIMUTH,
    CONF_TILT_AZIMUTH_ENTITY,
    CONF_TILT_DEG,
    CONF_TILT_END,
    CONF_TILT_START,
    DEFAULT_LOADS,
    DEFAULT_STEPS,
    DEFAULTS,
    DOMAIN,
    FETCH_TIMEOUT_S,
    LEARN_SAMPLE_INTERVAL,
    LEGACY_SHED_LIST,
    METER_SAMPLE_INTERVAL,
    MOVE_REFETCH_KM,
    NUMBER_DEFAULTS,
    NUMBER_RESERVE,
    NUMBER_SITE_HORIZON,
    PLAN_INTERVAL,
    BAD_WEEK_QUANTILE,
    SCENARIO_BAD,
    SCENARIO_EXPECTED,
    SHED_STORAGE_KEY,
    SLOW_WEATHER_MAX_AGE,
    STORAGE_VERSION,
    WEATHER_MAX_AGE,
    WEATHER_STALE_AFTER,
)
from .core import destination as dest
from .core.battery import BatteryConfig, GeneratorConfig
from .core.forecastcheck import ForecastCheck, day_net_wh
from .core.learn import Learner, Mode, Phase, apply_to_description
from .core.loadcheck import NIGHT_ELEVATION, EnergyMeter, LoadCheck, fitted_baseline_w, hour_key, last_night
from .core.loads import BaseLoad, Load, LoadModel, ShedStep, parse_load, parse_step
from .core.planner import (
    FULL_SOC,
    DaySummary,
    Plan,
    PlannerConfig,
    advice,
    cycle_day,
    daily_summary,
    generator_runs_iso,
    level_by_day,
    make_plan,
    model_day_pv,
    power_level,
    week_rows,
)
from .core.pv import ArrayConfig, TiltPlan
from .core.solar import position
from .core.tracking import CHECK_DAYS, FURNACE_KEY, Seen, Tracking, schedule_check
from .core.weather import (
    AIR_URL,
    ENSEMBLE_URL,
    FORECAST_URL,
    MODEL_NAMES,
    AirPeriod,
    Conditions,
    air_params,
    compare_params,
    ensemble_params,
    ensemble_summary,
    forecast_params,
    parse_air,
    parse_conditions,
    parse_ensemble,
    parse_forecast,
    parse_models,
    pessimistic,
)

_LOGGER = logging.getLogger(__name__)

MODEL_CHECK_OK = (0.7, 1.3)  # last night's measured ÷ modelled load outside this band is reported as a problem

type OffgridConfigEntry = ConfigEntry[OffgridCoordinator]


@dataclass
class PlannerData:
    plan: Plan
    soc: float
    weather_fetched: datetime | None
    weather_stale: bool
    loads: list[Load]
    daily: dict[str, list[DaySummary]]
    load_check: LoadCheck | None
    problems: list[str]
    always_on: list[dict[str, Any]]
    baseline_w: float
    baseline_fit_w: float | None  # the baseline that would have matched last night
    model_pv: dict[str, dict[str, float]]  # {model name: {"today": Wh, "tomorrow": Wh}}
    ensemble: dict[str, dict[str, float | int]]  # per ensemble model: members, low-member ÷ median
    air: list[AirPeriod]
    destination: Destination | None = None
    level: str = "normal"  # surplus / normal / conserve / critical, today
    level_reason: str = ""
    level_by_day: list[tuple[date, str]] = field(default_factory=list)
    forecast_check: dict[str, Any] = field(default_factory=dict)  # per scenario and lead: daily net Wh, forecast vs measured
    tilt_azimuth: tuple[float, str] = (180.0, "option")  # where the panels face when tilted, and its source
    schedule_check: list[dict[str, Any]] = field(default_factory=list)  # per seen load: modelled vs actual hours
    furnace: dict[str, Any] = field(default_factory=dict)  # the furnace fit: W/°C used, fitted, option, days
    night_profile: list[dict[str, Any]] = field(default_factory=list)  # measured vs modelled W by night hour


@dataclass
class Destination:
    """A planned stop: the plan for another site and date range, from the forecast or past years."""

    request: dict[str, Any]  # name, latitude, longitude, start, days, soc, timezone
    source: str  # "forecast" or "climatology"
    fetched: datetime | None
    plan: Plan
    daily: dict[str, list[DaySummary]]

    @property
    def planning(self):
        return self.plan.scenarios[self.plan.planning_scenario]

    def attrs(self) -> dict[str, Any]:
        sc = self.planning
        return {"destination": self.request, "source": self.source,
                "fetched": self.fetched.isoformat() if self.fetched else None,
                "planning_scenario": self.plan.planning_scenario, "advice": advice(sc),
                "shed_steps": sc.shed_steps, "generator_runs": generator_runs_iso(sc),
                "by_day": [{"date": day.isoformat(), "level": level} for day, level in sc.day_levels],
                "week": week_rows(self.daily, self.plan.planning_scenario)}


def air_now(d: PlannerData) -> AirPeriod | None:
    """The air-quality hour containing now; None when the cached forecast doesn't reach now (stale)."""
    now = dt_util.utcnow()
    return next((p for p in d.air if p.start <= now < p.start + timedelta(hours=1)), None)


def air_window(d: PlannerData) -> list[AirPeriod]:
    """Air-quality hours from the current hour to AIR_LOOKAHEAD ahead."""
    now = dt_util.utcnow()
    return [p for p in d.air if now - timedelta(hours=1) < p.start <= now + AIR_LOOKAHEAD]


def _item(summary: str, description: str) -> dict[str, Any]:
    return {"uid": uuid.uuid4().hex, "summary": summary, "description": description, "status": "needs_action"}


def _is_legacy_seed(items: list[dict[str, Any]]) -> bool:
    return [(i.get("summary"), i.get("description"), i.get("status")) for i in items] == [
        (name, desc, "needs_action") for name, desc in LEGACY_SHED_LIST]


def _km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 6371 * 2 * math.asin(math.sqrt(a))


class OffgridCoordinator(DataUpdateCoordinator[PlannerData]):
    config_entry: OffgridConfigEntry

    def __init__(self, hass: HomeAssistant, entry: OffgridConfigEntry) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=PLAN_INTERVAL)
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self._cache: dict[str, Any] = {}
        self._conditions: list[Conditions] = []
        self._conditions_key: str | None = None
        # Ensemble and air quality: big and slow-changing, so a separate store written every ~6 h (SD card).
        self._slow_store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.slow")
        self._slow: dict[str, Any] = {}
        self.numbers: dict[str, float] = dict(NUMBER_DEFAULTS)
        self._shed_store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.{SHED_STORAGE_KEY}")
        # To-do style items {"uid", "summary", "description", "status"}: loads, and shed steps (top = first).
        self.load_items: list[dict[str, Any]] = []
        self.step_items: list[dict[str, Any]] = []
        # Local dates (ISO, newest last) on which the measured SOC was full, for 'unless full' loads.
        self.full_days: list[str] = []
        # The shed level published for the current cycle: {"cycle": ISO date, "level": n}. The next plan of the same
        # cycle may raise it but not lower it (0.15.0: hourly replans flipped the lights).
        self.held: dict[str, Any] = {}
        self._level: str | None = None  # the last power level, for its hysteresis
        self.learner: Learner | None = None
        self.learn_uid: str | None = None
        self.learn_mode: Mode = Mode.STEP
        self.learn_last_w: float | None = None
        self._learn_unsub: CALLBACK_TYPE | None = None
        self._shed_listeners: list[Callable[[], None]] = []
        self.meter = EnergyMeter()
        # Planned destination: the request and the raw responses, so it replans offline after a restart.
        self._dest_store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.destination")
        self._dest: dict[str, Any] = {}
        self._dest_cached: tuple[str, Destination | None] | None = None
        self._meter_store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.meter")
        # Daily net-energy forecasts and the measured SOC change, to score the forecast (~35 days, small).
        self._check_store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.forecast")
        self.check = ForecastCheck()
        self._check_dirty = False
        # What actually ran (seen loads, the furnace, night hours), ~14 days; saved by the plan refresh.
        self._tracking_store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.tracking")
        self.tracking = Tracking()
        self._seen: dict[str, Seen] = {}  # tracking key → its entity
        self._seen_unsub: CALLBACK_TYPE | None = None
        self._heat_fit: float | None = None
        self._tracking_dirty = False

    def opt(self, key: str) -> Any:
        return self.config_entry.options.get(key, self.config_entry.data.get(key, DEFAULTS.get(key)))

    async def async_load_cache(self) -> None:
        self._cache = await self._store.async_load() or {}
        self._slow = await self._slow_store.async_load() or {}
        if not self._slow and self._cache.get("ensemble"):
            # 0.5 cache: keep the old ensemble usable offline; with no "fetched" it is refreshed when online.
            self._slow = {"lat": self._cache.get("lat"), "lon": self._cache.get("lon"),
                          "ensemble": self._cache.pop("ensemble")}
        self._dest = await self._dest_store.async_load() or {}
        self.check = ForecastCheck.from_dict(await self._check_store.async_load())
        self.tracking = Tracking.from_dict(await self._tracking_store.async_load())
        meter = await self._meter_store.async_load()
        if meter:
            self.meter.hours = meter.get("hours", {})
        stored = await self._shed_store.async_load()
        if stored is not None and "loads" in stored:
            self.load_items, self.step_items = stored["loads"], stored.get("steps", [])
            self.full_days = stored.get("full_days", [])
            self.held = stored.get("held", {})
            return
        if stored is None or _is_legacy_seed(stored.get("items", [])):
            self.load_items = [_item(name, desc) for name, desc in DEFAULT_LOADS]
            self.step_items = [_item(name, desc) for name, desc in DEFAULT_STEPS]
        else:
            # 0.1/0.2 edited single list: every item becomes a load, and a "→ off" step in the same order.
            self.load_items = stored.get("items", [])
            self.step_items = [_item(f"{i['summary']} → off", f"{i['summary']}: off") for i in self.load_items]
        await self._shed_store.async_save(self._lists())

    # --- shed list ---------------------------------------------------------------

    @callback
    def async_add_shed_listener(self, update: Callable[[], None]) -> CALLBACK_TYPE:
        self._shed_listeners.append(update)
        return lambda: self._shed_listeners.remove(update)

    @callback
    def _notify_ui(self) -> None:
        """Update the shed list and learning entities only (not every planner sensor)."""
        for update in list(self._shed_listeners):
            update()

    def _lists(self) -> dict[str, Any]:
        return {"loads": self.load_items, "steps": self.step_items, "full_days": self.full_days, "held": self.held}

    async def async_save_lists(self) -> None:
        self.held = {}  # an edited list is a new plan: let its level apply at once
        await self._shed_store.async_save(self._lists())
        self._notify_ui()
        await self.async_refresh()  # edits are rare: replan now rather than after the debounce

    def load_item(self, uid: str | None) -> dict[str, Any] | None:
        return next((i for i in self.load_items if i["uid"] == uid), None)

    @callback
    def async_watch_soc(self) -> CALLBACK_TYPE:
        """Replan as soon as the SOC sensor recovers, e.g. a BLE shunt that reports a few seconds after startup."""

        @callback
        def _changed(event) -> None:
            new = event.data.get("new_state")
            if new is None or new.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                return
            try:
                newly_full = self._note_full(float(new.state))
                self._note_soc(float(new.state))
            except ValueError:
                newly_full = False
            if not self.last_update_success or newly_full:
                self.hass.async_create_task(self.async_request_refresh())

        return async_track_state_change_event(self.hass, [self.opt(CONF_SOC_ENTITY)], _changed)

    @callback
    def _note_full(self, soc: float) -> bool:
        """Remember today as a full-charge day. True the first time today (one store write per full day)."""
        today = dt_util.now().date().isoformat()
        if soc < FULL_SOC or today in self.full_days:
            return False
        self.full_days = [*self.full_days, today][-14:]  # 14: the schedule check looks back a week
        self._shed_store.async_delay_save(self._lists, 60)
        return True

    @callback
    def _note_soc(self, soc: float) -> None:
        # Memory only: a delayed save from here would be pushed back by every SOC change (~1/min) and never land.
        # The plan refresh saves it.
        if self.check.note_soc(dt_util.now().date(), soc):
            self._check_dirty = True

    # --- what actually ran (schedule check, furnace fit) ---------------------------------

    @callback
    def _track_seen(self, loads: list[Load]) -> None:
        """Follow every seen load's entity and the furnace's; resubscribe when the set changes."""
        seen = {ld.name: ld.seen for ld in loads if ld.seen is not None and ld.in_use}
        if furnace := self.opt(CONF_FURNACE_ENTITY):
            seen[FURNACE_KEY] = Seen(furnace)
        if seen != self._seen or self._seen_unsub is None:
            if self._seen_unsub:
                self._seen_unsub()
                self._seen_unsub = None
            self._seen = seen
            if seen:
                self._seen_unsub = async_track_state_change_event(
                    self.hass, sorted({s.entity_id for s in seen.values()}), self._seen_changed)
        now = dt_util.utcnow()
        for key, s in self._seen.items():  # a sample per refresh too: a long steady state has no events
            self._seen_update(key, s, now)

    @callback
    def _seen_changed(self, event) -> None:
        now = dt_util.utcnow()
        for key, s in self._seen.items():
            if s.entity_id == event.data["entity_id"]:
                self._seen_update(key, s, now)

    @callback
    def _seen_update(self, key: str, seen: Seen, now: datetime) -> None:
        state = self.hass.states.get(seen.entity_id)
        self.tracking.update(key, now, seen.is_on(state.state if state else None), dt_util.get_default_time_zone())
        self._tracking_dirty = True

    @callback
    def async_stop_tracking(self) -> None:
        if self._seen_unsub:
            self._seen_unsub()
            self._seen_unsub = None

    def _what_ran(self, loads: list[Load], load_model, scenario_periods, now: datetime, today: date,
                  problems: list[str], modelled_w: dict[str, float]) -> tuple[list[dict], list[dict]]:
        """Bookkeeping per refresh: yesterday's degree-hours, complete night hours, the schedule check."""
        zone = dt_util.get_default_time_zone()
        yesterday = today - timedelta(days=1)
        temps = [p.temp_c for p in scenario_periods if dt_util.as_local(p.start + timedelta(minutes=30)).date()
                 == yesterday]
        self.tracking.note_degree_hours(yesterday, temps, load_model.base.heat_balance_c)
        lat, lon = self.hass.config.latitude, self.hass.config.longitude
        for key, (wh, covered) in self.meter.hours.items():
            start = datetime.fromisoformat(key)
            if covered >= 0.9 * 3600 and key in modelled_w and start + timedelta(hours=1) <= now \
                    and position(start + timedelta(minutes=30), lat, lon)[0] < NIGHT_ELEVATION:
                self.tracking.note_night_hour(key, wh * 3600 / covered, modelled_w[key], dt_util.as_local(start).hour)
        self.tracking.prune(today)

        def earned(d: date) -> bool:
            return d.isoformat() in self.full_days

        rows = []
        for ld in loads:
            if ld.seen is None or not ld.in_use:
                continue
            actual = self.tracking.complete_days(ld.name, today, CHECK_DAYS, zone)
            check = schedule_check(actual, {d: load_model.modelled_hours(ld.name, d, earned) for d, _ in actual})
            rows.append({"name": ld.name, "entity": ld.seen.entity_id, **(check or {"days": 0})})
            if check and check["off"]:
                problems.append(f"Load '{ld.name}' ran {check['actual_h']:g} h/day over the last {check['days']} "
                                f"days, but its schedule gives {check['modelled_h']:g} h: update its hours.")
        return rows, self.tracking.night_profile()

    # --- measured load (for the model check) -----------------------------------------

    @callback
    def async_start_meter(self) -> CALLBACK_TYPE | None:
        if not self.opt(CONF_BATTERY_POWER):
            return None
        return async_track_time_interval(self.hass, self._async_meter_sample, METER_SAMPLE_INTERVAL)

    async def _async_meter_sample(self, now: datetime) -> None:
        state = self.hass.states.get(self.opt(CONF_BATTERY_POWER))
        try:
            discharge_w = -float(state.state) if state else None
        except ValueError:
            discharge_w = None
        self.meter.add(now, discharge_w)
        # Batch writes: the SD card doesn't need a save every few seconds.
        self._meter_store.async_delay_save(lambda: {"hours": self.meter.hours}, 600)

    # --- learning ------------------------------------------------------------------

    def _load_power_w(self) -> float | None:
        """Instant load power from the battery (and PV) sensors: load = PV − battery charge power."""
        def num(entity_id):
            state = self.hass.states.get(entity_id) if entity_id else None
            try:
                return float(state.state) if state else None
            except ValueError:
                return None

        battery = num(self.opt(CONF_BATTERY_POWER))
        if battery is None:
            return None
        pv = num(self.opt(CONF_PV_POWER)) if self.opt(CONF_PV_POWER) else 0.0
        return None if pv is None else pv - battery

    @callback
    def async_learn_start(self) -> None:
        self.async_learn_cancel()
        if not self.opt(CONF_BATTERY_POWER):
            self.learner = Learner(self.learn_mode)
            self.learner.phase, self.learner.message = Phase.FAILED, "Set a battery power sensor in the options."
        elif self.load_item(self.learn_uid) is None:
            self.learner = Learner(self.learn_mode)
            self.learner.phase, self.learner.message = Phase.FAILED, "Choose which load to learn first."
        else:
            self.learner = Learner(self.learn_mode)
            self._learn_unsub = async_track_time_interval(self.hass, self._async_learn_sample, LEARN_SAMPLE_INTERVAL)
        self._notify_ui()

    @callback
    def async_learn_cancel(self) -> None:
        if self._learn_unsub:
            self._learn_unsub()
            self._learn_unsub = None

    async def _async_learn_sample(self, now: datetime) -> None:
        learner = self.learner
        if learner is None:
            return
        load_w = self._load_power_w()
        if load_w is not None:
            self.learn_last_w = load_w
            learner.feed(now, load_w)
        await self._async_learn_after_step()

    async def async_learn_finish(self) -> None:
        if self.learner is None:
            return
        self.learner.finish()
        await self._async_learn_after_step()

    async def _async_learn_after_step(self) -> None:
        learner = self.learner
        if learner.phase in (Phase.DONE, Phase.FAILED):
            self.async_learn_cancel()
            item = self.load_item(self.learn_uid)
            if learner.phase == Phase.DONE and item is not None and learner.result.watts > 0:
                item["description"] = apply_to_description(item.get("description"), learner.result.watts)
                await self.async_save_lists()
        self._notify_ui()

    def suggested_baseline_w(self) -> float | None:
        return self.data.baseline_fit_w if self.data else None

    async def async_baseline_from_last_night(self) -> None:
        new = self.suggested_baseline_w()
        if new is None:
            return
        _LOGGER.info("Baseline %s W → %s W from last night's battery draw", self.opt(CONF_BASELINE_W), new)
        # The options change reloads the entry: save the meter first so last night survives the reload.
        await self._meter_store.async_save({"hours": self.meter.hours})
        self.hass.config_entries.async_update_entry(
            self.config_entry, options={**self.config_entry.options, CONF_BASELINE_W: new})

    async def async_set_number(self, key: str, value: float) -> None:
        self.numbers[key] = value
        await self.async_refresh()

    # --- weather ---------------------------------------------------------------

    async def _fetch_json(self, url: str, params: dict[str, str]) -> dict[str, Any]:
        session = async_get_clientsession(self.hass)
        async with asyncio.timeout(FETCH_TIMEOUT_S):
            resp = await session.get(url, params=params)
            resp.raise_for_status()
            return await resp.json()

    async def _fetch_optional(self, what: str, url: str, params: dict[str, str]) -> dict[str, Any] | None:
        try:
            return await self._fetch_json(url, params)
        except (TimeoutError, aiohttp.ClientError) as err:
            _LOGGER.debug("%s unavailable: %s", what, err)
            return None

    def conditions(self) -> tuple[datetime | None, list[Conditions]]:
        """(fetched, hourly conditions) straight from the cache: independent of SOC, so it survives a failed plan."""
        fetched = self._cache.get("fetched")
        if not fetched or not self._cache.get("forecast"):
            return None, []
        if self._conditions_key != fetched:
            self._conditions = parse_conditions(self._cache["forecast"])
            self._conditions_key = fetched
        return dt_util.parse_datetime(fetched), self._conditions

    async def _maybe_refresh_weather(self, lat: float, lon: float) -> None:
        now = dt_util.utcnow()

        def moved(cache: dict[str, Any]) -> bool:
            return cache.get("lat") is None or _km(cache["lat"], cache["lon"], lat, lon) > MOVE_REFETCH_KM

        def due(cache: dict[str, Any], max_age: timedelta) -> bool:
            fetched = cache.get("fetched")
            return not fetched or moved(cache) or now - dt_util.parse_datetime(fetched) >= max_age

        if not due(self._cache, WEATHER_MAX_AGE):
            return
        try:
            forecast = await self._fetch_json(FORECAST_URL, forecast_params(lat, lon))
        except (TimeoutError, aiohttp.ClientError) as err:
            # Offline is normal off-grid: keep planning from the cached forecast.
            _LOGGER.debug("Forecast fetch failed, using cache: %s", err)
            return
        models = await self._fetch_optional("Model comparison", FORECAST_URL, compare_params(lat, lon))
        if models is None and not moved(self._cache):
            models = self._cache.get("models")  # an hour old beats nothing; a different site's is wrong
        self._cache = {"fetched": now.isoformat(), "lat": round(lat, 2), "lon": round(lon, 2),
                       "forecast": forecast, "models": models}
        await self._store.async_save(self._cache)

        # Checked only after a successful main fetch (we're online), so it lags by at most WEATHER_MAX_AGE.
        if not due(self._slow, SLOW_WEATHER_MAX_AGE):
            return
        keep = {} if moved(self._slow) else self._slow
        fresh = {"ensemble": (await self._fetch_optional("Ensemble forecast", ENSEMBLE_URL, ensemble_params(lat, lon))
                              if self.opt(CONF_ENSEMBLE) else None),
                 "air": await self._fetch_optional("Air quality forecast", AIR_URL, air_params(lat, lon))}
        complete = fresh["air"] is not None and (fresh["ensemble"] is not None or not self.opt(CONF_ENSEMBLE))
        self._slow = {
            # Only a complete fetch resets the clock; otherwise retry with the next hourly fetch.
            "fetched": now.isoformat() if complete else keep.get("fetched"),
            "lat": round(lat, 2), "lon": round(lon, 2),
            **{k: v if v is not None else keep.get(k) for k, v in fresh.items()}}
        await self._slow_store.async_save(self._slow)

    # --- inputs ----------------------------------------------------------------

    def current_soc(self) -> float:
        """The battery SOC now (0-100); raises UpdateFailed when the sensor is unavailable."""
        return self._soc()

    def _soc(self) -> float:
        entity_id = self.opt(CONF_SOC_ENTITY)
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            raise UpdateFailed(f"{entity_id} is unavailable")
        try:
            return max(0.0, min(100.0, float(state.state)))
        except ValueError as err:
            raise UpdateFailed(f"{entity_id} is not numeric: {state.state}") from err

    def _loads(self) -> tuple[list[Load], list[ShedStep], list[str]]:
        """Parse both lists. Unparseable items are reported as problems, not silently dropped."""
        loads, steps, problems = [], [], []
        for item in self.load_items:
            load = parse_load(item.get("summary", ""), item.get("description"), item.get("status") == "completed")
            if load is None:
                problems.append(f"Load '{item.get('summary')}': no wattage (e.g. '40 W, 24/7')")
            else:
                loads.append(load)
        for item in self.step_items:
            step = parse_step(item.get("summary", ""), item.get("description"), item.get("status") == "completed")
            if step is None:
                problems.append(f"Shed step '{item.get('summary')}': use 'Load name: schedule' (e.g. 'NAS: 18-22')")
            else:
                steps.append(step)
        return loads, steps, problems

    def tilt_azimuth(self, here: bool = True) -> tuple[float, str]:
        """Where the panels face when tilted, and from where: the helper entity when set and valid (here, now),
        else the fixed option (also for planned destinations: the trailer's facing there is not known)."""
        entity = self.opt(CONF_TILT_AZIMUTH_ENTITY)
        if here and entity and (state := self.hass.states.get(entity)) is not None:
            try:
                az = float(state.state)
            except ValueError:
                az = None
            if az is not None and 0 <= az <= 360:
                return az % 360, entity
        return float(self.opt(CONF_TILT_AZIMUTH)), "option"

    @callback
    def async_watch_tilt(self) -> CALLBACK_TYPE | None:
        """Replan soon after the tilt direction helper changes (the hourly plan would be slow to show it)."""
        if not (entity := self.opt(CONF_TILT_AZIMUTH_ENTITY)):
            return None

        @callback
        def _changed(event) -> None:
            self.hass.async_create_task(self.async_request_refresh())

        return async_track_state_change_event(self.hass, [entity], _changed)

    def _configs(self, loads, steps, tz: str, here: bool = True):
        """The array, battery, load model, generator and planner settings for a site in time zone `tz`."""
        array = ArrayConfig(rated_w=float(self.opt(CONF_RATED_W)), k=float(self.opt(CONF_SYSTEM_FACTOR)),
                            site_horizon=self.numbers[NUMBER_SITE_HORIZON])
        load_model = LoadModel(
            BaseLoad(baseline_w=float(self.opt(CONF_BASELINE_W)), fridge_w=float(self.opt(CONF_FRIDGE_W)),
                     heat_w_per_degc=self._heat_fit if self._heat_fit is not None
                     else float(self.opt(CONF_HEAT_W_PER_DEGC))),
            tuple(loads), tuple(steps), tz=tz)
        generator = (GeneratorConfig(charge_w=float(self.opt(CONF_GEN_CHARGE_W)),
                                     allowed_start_hour=float(self.opt(CONF_GEN_START)),
                                     allowed_end_hour=float(self.opt(CONF_GEN_END)), tz=tz)
                     if self.opt(CONF_GENERATOR) else None)
        cfg = PlannerConfig(
            reserve_soc=self.numbers[NUMBER_RESERVE],
            jack_wh_per_day=float(self.opt(CONF_JACK_WH)),
            tilt=TiltPlan(tilt_deg=float(self.opt(CONF_TILT_DEG)), panel_az=self.tilt_azimuth(here)[0],
                          start_hour=float(self.opt(CONF_TILT_START)),
                          end_hour=float(self.opt(CONF_TILT_END)), tz=tz))
        battery = BatteryConfig(capacity_wh=float(self.opt(CONF_CAPACITY_WH)))
        return array, battery, load_model, generator, cfg

    # --- planned destination -------------------------------------------------------

    async def async_plan_destination(self, data: dict[str, Any]) -> dict[str, Any]:
        """Fetch weather for a site and dates, store it and replan. Never raises when offline: returns an error."""
        start, days = data["start_date"], data["days"]
        request = {"name": data.get("name"), "latitude": data["latitude"], "longitude": data["longitude"],
                   "start": start.isoformat(), "days": days, "soc": data["soc"],
                   "timezone": data.get("timezone") or str(self.hass.config.time_zone)}
        source = dest.source_for(start, days, dt_util.now().date())
        raw = {}
        for label, (url, params) in dest.requests(source, request["latitude"], request["longitude"],
                                                  start, days).items():
            try:
                raw[label] = await self._fetch_json(url, params)
            except (TimeoutError, aiohttp.ClientError) as err:
                _LOGGER.debug("Destination %s unavailable: %s", label, err)
        if not dest.scenarios(source, raw, start, days):
            return {"error": "No weather available for that site and dates (offline?). Nothing changed."}
        self._dest = {"request": request, "source": source, "fetched": dt_util.utcnow().isoformat(), "raw": raw}
        await self._dest_store.async_save(self._dest)
        await self.async_refresh()
        d = self.data.destination if self.data else None
        if d is None or d.request != request or not self.last_update_success:
            return {"error": "Stored, but the plan failed (SOC sensor unavailable?); it replans on the next update."}
        return d.attrs()

    async def async_clear_destination(self) -> None:
        self._dest = {}
        await self._dest_store.async_save(self._dest)
        await self.async_refresh()

    async def _destination(self, loads: list[Load], steps: list[ShedStep]) -> Destination | None:
        """The destination plan, recomputed only when its inputs change. A failure never breaks the main plan."""
        if not self._dest:
            return None
        sig = repr((self._dest["fetched"], self._dest["request"], self.load_items, self.step_items, self.numbers,
                    dict(self.config_entry.data), dict(self.config_entry.options)))
        if self._dest_cached and self._dest_cached[0] == sig:
            return self._dest_cached[1]
        try:
            req = self._dest["request"]
            start, tz = date.fromisoformat(req["start"]), req["timezone"]
            weather = dest.scenarios(self._dest["source"], self._dest["raw"], start, req["days"])
            array, battery, load_model, generator, cfg = self._configs(loads, steps, tz, here=False)
            now = datetime.combine(start, time(), tzinfo=ZoneInfo(tz)).astimezone(UTC)
            plan = await self.hass.async_add_executor_job(
                make_plan, weather, now, req["soc"], req["latitude"], req["longitude"], array, battery,
                load_model, generator, replace(cfg, horizon_hours=req["days"] * 24, report_today=False),
                SCENARIO_BAD if SCENARIO_BAD in weather else SCENARIO_EXPECTED)
            result = Destination(req, self._dest["source"], dt_util.parse_datetime(self._dest["fetched"]), plan,
                                 {name: daily_summary(sc, tz) for name, sc in plan.scenarios.items()})
        except Exception:
            _LOGGER.exception("Destination plan failed")
            result = None
        self._dest_cached = (sig, result)
        return result

    # --- plan ------------------------------------------------------------------

    async def _async_update_data(self) -> PlannerData:
        lat, lon = self.hass.config.latitude, self.hass.config.longitude
        tz = str(self.hass.config.time_zone)
        await self._maybe_refresh_weather(lat, lon)
        if not self._cache.get("forecast"):
            raise UpdateFailed("No forecast yet (never online since setup)")
        soc = self._soc()
        self._note_full(soc)
        self._note_soc(soc)
        loads, steps, problems = self._loads()
        now = dt_util.utcnow()
        today = dt_util.now().date()
        self._track_seen(loads)
        fit, fit_days = (self.tracking.furnace_fit(today, float(self.opt(CONF_FURNACE_W)), dt_util.get_default_time_zone())
                         if self.opt(CONF_FURNACE_ENTITY) else (None, 0))
        self._heat_fit = fit
        furnace = {"w_per_degc": fit if fit is not None else float(self.opt(CONF_HEAT_W_PER_DEGC)),
                   "fitted": fit, "option": float(self.opt(CONF_HEAT_W_PER_DEGC)), "heating_days": fit_days,
                   "entity": self.opt(CONF_FURNACE_ENTITY), "furnace_w": float(self.opt(CONF_FURNACE_W))}

        scenarios = {SCENARIO_EXPECTED: parse_forecast(self._cache["forecast"])}
        ensemble: dict[str, dict[str, float | int]] = {}
        if self._slow.get("ensemble") and self.opt(CONF_ENSEMBLE):
            members = parse_ensemble(self._slow["ensemble"])
            scenarios[SCENARIO_BAD] = pessimistic(scenarios[SCENARIO_EXPECTED], members, BAD_WEEK_QUANTILE,
                                                 start=now, hours=168)
            ensemble = ensemble_summary(members, BAD_WEEK_QUANTILE, start=now, hours=168)

        array, battery, load_model, generator, cfg = self._configs(loads, steps, tz)
        problems += load_model.problems()
        now_cycle = cycle_day(now, dt_util.get_time_zone(tz))
        held = None
        if self.held.get("cycle") == now_cycle.isoformat():
            if "steps" in self.held:
                held = (now_cycle, frozenset(int(i) for i in self.held["steps"]))
            elif "level" in self.held:  # stored by 0.15: the first N steps
                held = (now_cycle, frozenset(range(int(self.held["level"]))))
        cfg = replace(cfg, full_today=today.isoformat() in self.full_days,
                      prev_night_earned=(today - timedelta(days=1)).isoformat() in self.full_days, held=held)

        # The simulation is CPU-bound (a few hundred ms on a Pi at most): keep it off the event loop.
        plan = await self.hass.async_add_executor_job(
            make_plan, scenarios, now, soc, lat, lon, array, battery, load_model, generator, cfg,
            SCENARIO_BAD if SCENARIO_BAD in scenarios else SCENARIO_EXPECTED)

        daily = {name: daily_summary(sc, tz) for name, sc in plan.scenarios.items()}
        expected, planning = plan.scenarios[SCENARIO_EXPECTED], plan.scenarios[plan.planning_scenario]
        if planning.shed_level is not None:
            new_held = {"cycle": now_cycle.isoformat(), "steps": sorted(planning.shed_indices)}
            if new_held != self.held:
                self.held = new_held
                self._shed_store.async_delay_save(self._lists, 60)
        self._level, level_reason = power_level(expected, planning, soc, cfg.reserve_soc, self._level)

        zone = dt_util.get_time_zone(tz)
        if self.check.record(dt_util.as_local(now), {name: day_net_wh(sc.starts, sc.pv_w, sc.load_no_action_w, zone)
                                                    for name, sc in plan.scenarios.items()}):
            self._check_dirty = True
        if self._check_dirty:  # at most one small write per plan refresh (SD card)
            self._check_dirty = False
            self._check_store.async_delay_save(self.check.to_dict, 60)
        self.meter.prune(now)
        past = [p for p in scenarios[SCENARIO_EXPECTED] if p.start < now]
        # A past hour's night (the evening 12 h back) counts as earned only if that day saw a full charge.
        unearned = [(dt_util.as_local(p.start) - timedelta(hours=11, minutes=30)).date().isoformat()
                    not in self.full_days for p in past] if load_model.has_night_rule else None
        modelled = {hour_key(p.start): w for p, w in zip(past, load_model.series(past, limited=unearned), strict=True)}
        check = last_night(now, lat, lon, self.meter, modelled)
        if check and check.modelled_wh > 0 and not MODEL_CHECK_OK[0] <= check.ratio <= MODEL_CHECK_OK[1]:
            problems.append(f"Last night's real use was {check.ratio:.2f}× the model ({check.measured_wh:.0f} vs "
                            f"{check.modelled_wh:.0f} Wh): relearn the night loads or refit the baseline.")
        schedule_rows, night_profile = self._what_ran(loads, load_model, past, now, today, problems, modelled)
        if self._tracking_dirty:  # at most one small write per plan refresh (SD card)
            self._tracking_dirty = False
            self._tracking_store.async_delay_save(self.tracking.to_dict, 60)
        next_day = [p for p in scenarios[SCENARIO_EXPECTED] if now <= p.start < now + timedelta(hours=24)]

        models = parse_models(self._cache["models"]) if self._cache.get("models") else {}
        model_pv = await self.hass.async_add_executor_job(
            model_day_pv, models, scenarios[SCENARIO_EXPECTED], now, lat, lon, array, tz)
        model_pv = {MODEL_NAMES.get(k, k): v for k, v in model_pv.items()}

        fetched = dt_util.parse_datetime(self._cache["fetched"])
        return PlannerData(plan=plan, soc=soc, weather_fetched=fetched,
                           weather_stale=now - fetched > WEATHER_STALE_AFTER, loads=loads,
                           daily=daily, load_check=check, problems=problems,
                           always_on=load_model.always_on(next_day), baseline_w=load_model.base.baseline_w,
                           baseline_fit_w=fitted_baseline_w(check, load_model.base.baseline_w) if check else None,
                           model_pv=model_pv, ensemble=ensemble,
                           air=parse_air(self._slow["air"]) if self._slow.get("air") else [],
                           destination=await self._destination(loads, steps),
                           level=self._level, level_reason=level_reason,
                           level_by_day=level_by_day(expected, planning),
                           forecast_check=self.check.score(today, battery.capacity_wh),
                           tilt_azimuth=self.tilt_azimuth(),
                           schedule_check=schedule_rows, furnace=furnace, night_profile=night_profile)
