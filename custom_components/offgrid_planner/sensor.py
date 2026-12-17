"""Planner sensors."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    UnitOfDensity,
    UnitOfEnergy,
    UnitOfTime,
    UnitOfVolume,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import SCENARIO_EXPECTED
from .coordinator import OffgridConfigEntry, PlannerData, air_now, air_window
from .core.learn import Phase
from .core.planner import LEVELS, ScenarioPlan, Status, advice, generator_runs, generator_runs_iso, week_rows
from .entity import OffgridEntity

STATUS_OPTIONS = [s.name.lower() for s in Status]


def _expected(d: PlannerData) -> ScenarioPlan:
    return d.plan.scenarios[SCENARIO_EXPECTED]


def _planning(d: PlannerData) -> ScenarioPlan:
    return d.plan.scenarios[d.plan.planning_scenario]


def _model_attrs(d: PlannerData, day: str) -> dict[str, Any]:
    """Flat-array solar per forecast model, to show how much the models disagree."""
    models = {name: v[day] for name, v in d.model_pv.items() if day in v}
    if len(models) < 2:
        return {}
    return {"models_wh": models, "models_low_wh": min(models.values()), "models_high_wh": max(models.values())}


def _air_attrs(d: PlannerData) -> dict[str, Any]:
    now, ahead = air_now(d), air_window(d)

    def peak(attr):
        vals = [(getattr(p, attr), p.start) for p in ahead if getattr(p, attr) is not None]
        return max(vals, key=lambda x: x[0]) if vals else (None, None)

    pm, pm_at = peak("pm2_5")
    aod, _ = peak("aod")
    aqi, _ = peak("us_aqi")
    dust, _ = peak("dust")
    return {"us_aqi": now.us_aqi if now else None, "dust": now.dust if now else None,
            "max_pm2_5_24h": pm, "max_pm2_5_24h_at": pm_at, "max_aod_24h": aod, "max_us_aqi_24h": aqi,
            "max_dust_24h": dust,
            "forecast": [{"start": p.start.isoformat(), "aod": p.aod, "pm2_5": p.pm2_5, "dust": p.dust,
                          "us_aqi": p.us_aqi} for p in ahead]}


@dataclass(frozen=True, kw_only=True)
class PlannerSensorDescription(SensorEntityDescription):
    value: Callable[[PlannerData], Any]
    attrs: Callable[[PlannerData], dict[str, Any]] | None = None


def _by_day(sc: ScenarioPlan) -> list[dict[str, Any]]:
    return [{"date": day.isoformat(), "level": level} for day, level in sc.day_levels]


def _next_shed(sc: ScenarioPlan) -> dict[str, Any] | None:
    return {**sc.next_shed, "date": sc.next_shed["date"].isoformat()} if sc.next_shed else None


SENSORS: tuple[PlannerSensorDescription, ...] = (
    PlannerSensorDescription(
        key="status", device_class=SensorDeviceClass.ENUM, options=STATUS_OPTIONS,
        value=lambda d: d.plan.status.name.lower(),
        attrs=lambda d: {"advice": advice(_planning(d)),
                         "week": week_rows(d.daily, d.plan.planning_scenario),
                         "planning_scenario": d.plan.planning_scenario,
                         "shed_steps": _planning(d).shed_steps,
                         "step_effects": _planning(d).step_effects,
                         "next_shed": _next_shed(_planning(d)),
                         "problems": d.problems,
                         "tilt_recommended": _expected(d).tilt_recommended,
                         "weather_stale": d.weather_stale,
                         "ensemble": d.ensemble}),
    PlannerSensorDescription(
        key="power_level", device_class=SensorDeviceClass.ENUM, options=list(LEVELS),
        value=lambda d: d.level,
        attrs=lambda d: {"reason": d.level_reason,
                         # Today is the live level (with the measured-SOC backstop); later days are forecast.
                         "by_day": [{"date": day.isoformat(), "level": d.level if i == 0 else level}
                                    for i, (day, level) in enumerate(d.level_by_day)],
                         "shed_steps": _planning(d).shed_steps,
                         "inverter_overnight": _expected(d).tonight["on"] if _expected(d).tonight else None}),
    PlannerSensorDescription(
        key="min_soc_expected", native_unit_of_measurement=PERCENTAGE, device_class=SensorDeviceClass.BATTERY,
        suggested_display_precision=0,
        value=lambda d: round(_expected(d).with_plan.min_soc, 1),
        attrs=lambda d: {"min_soc_at": _expected(d).with_plan.min_soc_at,
                         "no_action_min_soc": round(_expected(d).no_action.min_soc, 1)}),
    PlannerSensorDescription(
        key="min_soc_bad_week", native_unit_of_measurement=PERCENTAGE, device_class=SensorDeviceClass.BATTERY,
        suggested_display_precision=0,
        value=lambda d: round(_planning(d).with_plan.min_soc, 1),
        attrs=lambda d: {"scenario": d.plan.planning_scenario,
                         "no_action_min_soc": round(_planning(d).no_action.min_soc, 1)}),
    PlannerSensorDescription(
        key="reserve_reached", device_class=SensorDeviceClass.TIMESTAMP,
        value=lambda d: _planning(d).no_action.first_below),
    PlannerSensorDescription(
        key="pv_today", native_unit_of_measurement=UnitOfEnergy.WATT_HOUR, device_class=SensorDeviceClass.ENERGY,
        suggested_display_precision=0, value=lambda d: round(_expected(d).pv_today_wh),
        attrs=lambda d: _model_attrs(d, "today")),
    PlannerSensorDescription(
        key="pv_today_full", native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY, suggested_display_precision=0,
        value=lambda d: round(_expected(d).pv_today_full_wh)),
    PlannerSensorDescription(
        key="load_model_check", state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=2,
        value=lambda d: round(d.load_check.ratio, 2) if d.load_check else None,
        attrs=lambda d: {"baseline_w": d.baseline_w, "always_on": d.always_on} | (
            {"night_profile": d.night_profile} | (
            {"measured_wh": d.load_check.measured_wh, "modelled_wh": d.load_check.modelled_wh,
             "hours": d.load_check.hours, "night_start": d.load_check.night_start,
             "night_end": d.load_check.night_end, "baseline_fit_w": d.baseline_fit_w} if d.load_check else
            {"note": "Needs a battery power sensor and one night of data."}))),
    PlannerSensorDescription(
        key="pv_tomorrow", native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY, suggested_display_precision=0,
        value=lambda d: round(_expected(d).pv_tomorrow_wh),
        attrs=lambda d: _model_attrs(d, "tomorrow")),
    PlannerSensorDescription(
        key="tilt_gain", native_unit_of_measurement=UnitOfEnergy.WATT_HOUR, suggested_display_precision=0,
        value=lambda d: round(_expected(d).tilt_gain_wh_per_day),
        attrs=lambda d: {"tilt_direction": round(d.tilt_azimuth[0]), "tilt_direction_from": d.tilt_azimuth[1]}),
    PlannerSensorDescription(
        key="shed_saving", native_unit_of_measurement=UnitOfEnergy.WATT_HOUR, suggested_display_precision=0,
        value=lambda d: round(_planning(d).shed_saving_wh_per_day)),
    PlannerSensorDescription(
        key="generator_hours", native_unit_of_measurement=UnitOfTime.HOURS,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
        value=lambda d: _planning(d).with_plan.generator_hours if _planning(d).generator_needed else 0.0),
    PlannerSensorDescription(
        key="generator_first_run", device_class=SensorDeviceClass.TIMESTAMP,
        value=lambda d: _planning(d).with_plan.generator_first_start if _planning(d).generator_needed else None),
    PlannerSensorDescription(
        key="generator_first_run_hours", native_unit_of_measurement=UnitOfTime.HOURS,
        suggested_display_precision=0,
        value=lambda d: next((r["hours"] for r in generator_runs(_planning(d))), 0.0),
        attrs=lambda d: {"runs": generator_runs_iso(_planning(d))}),
    PlannerSensorDescription(
        key="generator_energy", native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY, suggested_display_precision=1,
        value=lambda d: round(_planning(d).with_plan.generator_wh / 1000, 2) if _planning(d).generator_needed else 0.0,
        attrs=lambda d: {"runs": generator_runs_iso(_planning(d))}),
    PlannerSensorDescription(
        key="destination", device_class=SensorDeviceClass.ENUM, options=STATUS_OPTIONS,
        value=lambda d: d.destination.plan.status.name.lower() if d.destination else None,
        attrs=lambda d: d.destination.attrs() if d.destination else {"destination": None}),
    PlannerSensorDescription(
        key="shed_level", state_class=SensorStateClass.MEASUREMENT,
        value=lambda d: len(_planning(d).shed_steps),
        attrs=lambda d: {"steps": _planning(d).shed_steps, "of": _planning(d).step_total,
                         "restored": _planning(d).restored,
                         "generator_also_needed": _planning(d).generator_needed,
                         "saving_wh_per_day": round(_planning(d).shed_saving_wh_per_day),
                         "by_day": _by_day(_planning(d)), "next_shed": _next_shed(_planning(d))}),
    PlannerSensorDescription(
        key="generator_fuel", native_unit_of_measurement=UnitOfVolume.LITERS,
        device_class=SensorDeviceClass.VOLUME, suggested_display_precision=1,
        value=lambda d: round(_planning(d).with_plan.fuel_l, 2) if _planning(d).generator_needed else 0.0),
    PlannerSensorDescription(
        key="aerosol_optical_depth", state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=2,
        value=lambda d: (n := air_now(d)) and n.aod,
        attrs=_air_attrs),
    PlannerSensorDescription(
        key="pm2_5_forecast", device_class=SensorDeviceClass.PM25, state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfDensity.MICROGRAMS_PER_CUBIC_METER, suggested_display_precision=0,
        value=lambda d: (n := air_now(d)) and n.pm2_5),
    PlannerSensorDescription(
        # The planning scenario's daily net-energy error one day ahead (forecast − measured Wh; negative = too
        # dark). Attributes: every scenario and lead, with days scored and how often the day came out worse.
        # No state_class: a daily diagnostic, the recorder's history is enough.
        key="forecast_check", native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        entity_category=EntityCategory.DIAGNOSTIC, suggested_display_precision=0,
        value=lambda d: d.forecast_check.get(d.plan.planning_scenario, {}).get("lead_1", {}).get("bias_wh"),
        attrs=lambda d: {"scenarios": d.forecast_check, "planning_scenario": d.plan.planning_scenario,
                         "note": "bias_wh/mae_wh: forecast − measured net energy per day (solar − load, no "
                                 "shedding; measured = SOC change × capacity); below: share of days that came "
                                 "out worse than forecast"}),
    PlannerSensorDescription(
        # Loads that name an entity ('seen …'): modelled vs actual hours a day. State: how many are off schedule.
        key="load_schedule_check", entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda d: sum(1 for r in d.schedule_check if r.get("off")),
        attrs=lambda d: {"loads": d.schedule_check, "furnace": d.furnace,
                         "note": "Hours a day over the last complete days (7 at most) next to what the normal "
                                 "schedule gives, no shedding; off = more than 30 % apart 3 days running"}),
    PlannerSensorDescription(
        key="weather_updated", device_class=SensorDeviceClass.TIMESTAMP, entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda d: d.weather_fetched),
)


async def async_setup_entry(hass: HomeAssistant, entry: OffgridConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    coordinator = entry.runtime_data
    async_add_entities([*(PlannerSensor(coordinator, desc) for desc in SENSORS), LearningSensor(coordinator)])


class LearningSensor(OffgridEntity, SensorEntity):
    """Progress and instructions while learning a load."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [p.value for p in Phase]
    # Changes every second while learning; don't write it to the recorder.
    _unrecorded_attributes = frozenset({"load_power_now_w"})

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "learning")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.async_add_shed_listener(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        return True

    @property
    def native_value(self) -> str:
        learner = self.coordinator.learner
        return learner.phase.value if learner else Phase.IDLE.value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        c = self.coordinator
        learner = c.learner
        item = c.load_item(c.learn_uid)
        attrs: dict[str, Any] = {"load": item["summary"] if item else None, "mode": c.learn_mode.value,
                                 "load_power_now_w": None if c.learn_last_w is None else round(c.learn_last_w)}
        if learner:
            attrs["message"] = learner.message
            attrs["baseline_w"] = None if learner.baseline_w is None else round(learner.baseline_w)
            if learner.result:
                attrs.update(result_w=learner.result.watts, spread_w=learner.result.spread_w,
                             confident=learner.result.confident, samples=learner.result.samples)
        else:
            attrs["message"] = "Pick a load, press Start, then switch the load on when told."
        return attrs


class PlannerSensor(OffgridEntity, SensorEntity):
    entity_description: PlannerSensorDescription
    # The hourly SOC trajectory is for charts only; keep it out of the recorder (SD card).
    _unrecorded_attributes = frozenset({"soc_forecast", "week", "always_on", "forecast", "ensemble", "models_wh",
                                        "generator_runs"})

    def __init__(self, coordinator, description: PlannerSensorDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        if self.coordinator.data is None:
            return None
        return self.entity_description.value(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        d = self.coordinator.data
        if d is None:
            return None
        attrs = self.entity_description.attrs(d) if self.entity_description.attrs else {}
        if self.entity_description.key.startswith("min_soc"):
            sc = _expected(d) if self.entity_description.key == "min_soc_expected" else _planning(d)
            attrs["soc_forecast"] = [round(x, 1) for x in sc.with_plan.soc]
        return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in attrs.items()}
