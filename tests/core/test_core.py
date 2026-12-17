import datetime as dt
import math

import pytest
from core.battery import BatteryConfig, GeneratorConfig, simulate
from core.loads import BaseLoad, LoadModel, parse_load, parse_step
from core.planner import (
    PlannerConfig,
    Status,
    advice,
    cycle_day,
    generator_runs,
    level_by_day,
    make_plan,
    model_day_pv,
    power_level,
)
from core.pv import ArrayConfig, TiltPlan, low_sun_factor, pv_series
from core.solar import erbs_split, position
from core.weather import (
    WeatherPeriod,
    ensemble_summary,
    parse_air,
    parse_ensemble,
    parse_forecast,
    parse_models,
    percentile_member,
    pessimistic,
)

UTC = dt.UTC
TZ = "America/Phoenix"
YUMA = (32.69, -114.63)
COLO = (40.5, -105.5)


def week(start: dt.datetime, lat: float, lon: float, sky: float = 1.0, temp: float = 12.0, days: int = 7):
    """Hourly clear-sky (Haurwitz) weather scaled by `sky` (1 = clear)."""
    out = []
    for i in range(24 * days):
        t = start + dt.timedelta(hours=i)
        elev, _ = position(t + dt.timedelta(minutes=30), lat, lon)
        cz = math.sin(math.radians(elev))
        ghi = 1098 * cz * math.exp(-0.057 / cz) * sky if cz > 0.01 else 0.0
        out.append(WeatherPeriod(start=t, hours=1.0, ghi=ghi, temp_c=temp))
    return out


# --- solar -----------------------------------------------------------------

def test_solar_noon_june_colorado():
    elev, az = position(dt.datetime(2026, 6, 21, 19, 2, tzinfo=UTC), *COLO)
    assert elev == pytest.approx(72.9, abs=0.3)
    assert az == pytest.approx(180, abs=5)


def test_erbs_split_conserves_ghi():
    beam, diffuse = erbs_split(600, 45, dt.datetime(2026, 6, 1, tzinfo=UTC))
    assert beam + diffuse == pytest.approx(600)
    assert 0 < diffuse < beam


# --- pv --------------------------------------------------------------------

def test_low_sun_factor_site_horizon():
    typical = ArrayConfig()
    open_site = ArrayConfig(site_horizon=0.5)
    assert low_sun_factor(12, typical) == pytest.approx(0.51)
    assert low_sun_factor(12, open_site) == pytest.approx(0.755)
    assert low_sun_factor(1, typical) == 0.0
    assert low_sun_factor(50, typical) == 1.0


def test_tilt_helps_in_december_and_only_by_day():
    start = dt.datetime(2026, 12, 20, 7, tzinfo=UTC)
    wx = week(start, *COLO, days=1)
    arr = ArrayConfig()
    flat = sum(pv_series(wx, *COLO, arr))
    tilt = TiltPlan(tilt_deg=10, start_hour=0, end_hour=24, tz="America/Denver")
    tilted = sum(pv_series(wx, *COLO, arr, tilt))
    assert 1.2 < tilted / flat < 1.5
    north = TiltPlan(tilt_deg=10, panel_az=0, start_hour=0, end_hour=24, tz="America/Denver")
    assert sum(pv_series(wx, *COLO, arr, north)) < flat
    night_only = TiltPlan(tilt_deg=10, start_hour=20, end_hour=23, tz="America/Denver")
    assert sum(pv_series(wx, *COLO, arr, night_only)) == pytest.approx(flat)


def test_clear_december_day_matches_analysis():
    # analysis/: typical Colorado camp, clear Dec 21, flat ≈ 1.9–2.1 kWh at the PV input.
    wx = week(dt.datetime(2026, 12, 21, 7, tzinfo=UTC), *COLO, days=1)
    wh = sum(pv_series(wx, *COLO, ArrayConfig(charger_efficiency=1.0)))
    assert 1500 < wh < 2600


# --- loads -----------------------------------------------------------------

def test_parse_load_variants():
    ld = parse_load("Espresso", "1200 W, 0.3 h/day in 7-10, weekdays, needs inverter")
    assert (ld.watts, ld.hours_per_day, ld.needs_inverter) == (1200, 0.3, True)
    assert ld.schedule.describe() == "7-10 weekdays"
    star = parse_load("Starlink", "60W 8:00-17:00 weekdays DC")
    assert star.schedule.describe() == "8-17 weekdays" and not star.needs_inverter
    pi = parse_load("Pi", "6 W essential dc")
    assert pi.essential and pi.schedule.describe() == "24/7"
    inv = parse_load("Inverter", "35 W idle, 24/7, supply (estimate)")
    assert inv.supply and not inv.needs_inverter
    assert parse_load("Mystery", "sometimes") is None
    assert not parse_load("NAS", "40 W, 18-22", completed=True).in_use
    assert parse_load("Espresso", "1180 W measured, 0.3 h/day in 7-10").battery_side


def test_parse_step_forms():
    st = parse_step("NAS → evenings", "NAS: 18-22")
    assert st.load_name == "NAS" and st.schedule.describe() == "18-22"
    assert parse_step("Inverter -> off", None).schedule.describe() == "off"
    assert parse_step("Starlink → work hours", "Starlink: 8:30-17 weekdays, off weekends").schedule.describe() == \
        "8:30-17 weekdays, off weekends"
    assert parse_step("Just a note", None) is None
    assert not parse_step("NAS → off", "NAS: off", completed=True).enabled


def test_schedule_wraps_midnight_and_days():
    sch = parse_step("x", "Heater: 22-2 weekdays").schedule
    mon_23 = dt.datetime(2026, 9, 14, 23, tzinfo=UTC)
    sat_23 = dt.datetime(2026, 9, 19, 23, tzinfo=UTC)
    assert sch.active(mon_23) and not sch.active(sat_23)


def _trailer(**kw):
    loads = (
        parse_load("Inverter", "35 W idle, 24/7, supply"),
        parse_load("NAS", "40 W, 24/7"),
        parse_load("Starlink", "60 W, 24/7"),
        parse_load("Espresso", "1200 W, 0.5 h/day in 7-9"),
        parse_load("Router", "10 W, 24/7, DC, essential"),
    )
    steps = tuple(parse_step(lbl, desc) for lbl, desc in (
        ("Espresso → off", "Espresso: off"),
        ("NAS → evenings", "NAS: 18-22"),
        ("Inverter → 8-22", "Inverter: 8-22"),
        ("Router → off", "Router: off"),  # essential: never applied
        ("NAS → off", "NAS: off"),
        ("Inverter → off", "Inverter: off"),
    ))
    return LoadModel(BaseLoad(baseline_w=0, fridge_w=0, heat_w_per_degc=0), loads, steps, tz="UTC",
                     inverter_efficiency=1.0, **kw)


def test_steps_apply_in_order_and_skip_essential():
    lm = _trailer()
    assert [st.label for st in lm.active_steps()] == [
        "Espresso → off", "NAS → evenings", "Inverter → 8-22", "NAS → off", "Inverter → off"]
    day = [WeatherPeriod(dt.datetime(2026, 9, 14, h, tzinfo=UTC), 1.0, 0, 10.0) for h in range(24)]
    wh = [sum(lm.series(day, level)) for level in range(6)]
    # level 0: inverter 35×24 + NAS 40×24 + Starlink 60×24 + espresso 600 + router 240
    assert wh[0] == pytest.approx(840 + 960 + 1440 + 600 + 240)
    assert wh[1] == pytest.approx(wh[0] - 600)
    assert wh[2] == pytest.approx(wh[1] - 40 * 20)  # NAS only 18-22
    # Inverter 8-22 also stops Starlink 22-08 (10 h) and saves its own idle 10 h; NAS already within 18-22.
    assert wh[3] == pytest.approx(wh[2] - 35 * 10 - 60 * 10)
    assert wh[5] == pytest.approx(240)  # only the DC essential router is left


def test_most_restrictive_step_wins_regardless_of_order():
    lm = _trailer()
    reordered = LoadModel(lm.base, lm.loads, (parse_step("NAS → off", "NAS: off"),
                                              parse_step("NAS → evenings", "NAS: 18-22")), tz="UTC")
    evening = dt.datetime(2026, 9, 14, 19, tzinfo=UTC)
    assert "NAS" not in reordered.power_w(evening, 10.0, level=2)[1]


def test_step_effects_report_dependent_loads():
    lm = _trailer()
    day = [WeatherPeriod(dt.datetime(2026, 9, 14, h, tzinfo=UTC), 1.0, 0, 10.0) for h in range(24)]
    effects = lm.step_effects(day, 3)
    assert effects[2]["step"] == "Inverter → 8-22"
    assert effects[2]["also_cuts"] == ["Starlink"]
    assert effects[2]["saved_wh"] == pytest.approx(35 * 10 + 60 * 10)


def test_problems_flag_unknown_load():
    lm = LoadModel(BaseLoad(), (parse_load("NAS", "40 W, 24/7"),), (parse_step("Ghost → off", "Ghost: off"),))
    assert lm.problems() == ["Shed step 'Ghost → off': no load named 'Ghost'"]
    assert lm.active_steps() == []


# --- battery ---------------------------------------------------------------

def _flat_periods(n, start=dt.datetime(2026, 9, 14, 0, tzinfo=UTC)):
    return [WeatherPeriod(start + dt.timedelta(hours=i), 1.0, 0.0, 10.0) for i in range(n)]


def test_simulate_discharge_and_reserve():
    periods = _flat_periods(10)
    res = simulate(periods, 50, [0] * 10, [312] * 10, BatteryConfig(), reserve_soc=20)
    assert res.soc[-1] == pytest.approx(0.0)  # 3120 Wh from a 6240 Wh bank at 50%
    assert res.first_below == periods[6].start  # 50% - 5%/h: ends below 20% after 7 h
    assert res.unmet_wh == pytest.approx(0, abs=1e-6)


def test_simulate_curtails_when_full():
    periods = _flat_periods(3)
    res = simulate(periods, 99, [1000] * 3, [0] * 3, BatteryConfig(charge_efficiency=1.0), 20)
    assert res.soc[-1] == pytest.approx(100)
    assert res.curtailed_wh == pytest.approx(3000 - 62.4)


def test_generator_respects_quiet_hours_and_stop():
    periods = _flat_periods(48)
    gen = GeneratorConfig(charge_w=1000, start_soc=25, stop_soc=40, tz="UTC",
                          allowed_start_hour=8, allowed_end_hour=20)
    res = simulate(periods, 26, [0] * 48, [100] * 48, BatteryConfig(charge_efficiency=1.0), 20, gen)
    assert res.generator_first_start.hour >= 8
    assert 0 < res.generator_hours < 30
    assert res.fuel_l > 0


# --- weather parsing ---------------------------------------------------------

def test_parse_forecast_shifts_to_period_start():
    data = {"hourly": {"time": ["2026-09-16T13:00"], "shortwave_radiation": [400],
                       "direct_radiation": [300], "diffuse_radiation": [100], "temperature_2m": [20]}}
    (p,) = parse_forecast(data)
    assert p.start == dt.datetime(2026, 9, 16, 12, tzinfo=UTC) and p.beam_h == 300


def test_ensemble_percentile_member_picks_whole_member():
    data = {"hourly": {"time": ["2026-09-16T13:00", "2026-09-16T14:00"],
                       "shortwave_radiation": [500, 500],
                       "shortwave_radiation_member01": [100, 100],
                       "shortwave_radiation_member02": [300, 300],
                       "temperature_2m": [10, 10]}}
    members = parse_ensemble(data)
    assert len(members) == 3
    assert percentile_member(members, 0.0)[0].ghi == 100
    assert percentile_member(members, 0.5)[0].ghi == 300


def test_pessimistic_scales_main_forecast_by_ensemble_spread():
    start = dt.datetime(2026, 9, 16, 0, tzinfo=UTC)
    main = [WeatherPeriod(start + dt.timedelta(hours=h), 1.0, 500.0, 20.0, 400.0, 100.0) for h in range(48)]

    def member(day1, day2):
        return [WeatherPeriod(start + dt.timedelta(hours=h), 1.0, day1 if h < 24 else day2, 20.0) for h in range(48)]

    # Ensemble is much brighter overall than the main model; only its relative spread should matter.
    members = {"a": member(900, 900), "b": member(450, 900), "c": member(900, 300), "d": member(900, 900),
               "e": member(900, 900)}
    bad = pessimistic(main, members, q=0.0)
    assert bad[0].ghi == pytest.approx(500)  # darkest member "c" is normal on day 1
    assert bad[30].ghi == pytest.approx(500 * 300 / 900) and bad[30].beam_h == pytest.approx(400 / 3)
    assert all(b.ghi <= m.ghi for b, m in zip(bad, main, strict=True))


def test_parse_ensemble_multi_model_keys():
    data = {"hourly": {"time": ["2026-09-16T13:00"],
                       "shortwave_radiation_ncep_gefs025": [500],
                       "shortwave_radiation_member01_ncep_gefs025": [400],
                       "shortwave_radiation_ecmwf_ifs025_ensemble": [450],
                       "shortwave_radiation_member01_ecmwf_ifs025_ensemble": [None]}}
    members = parse_ensemble(data)
    assert set(members) == {"ncep_gefs025/member00", "ncep_gefs025/member01", "ecmwf_ifs025_ensemble/member00"}
    assert members["ncep_gefs025/member01"][0].ghi == 400


def test_pessimistic_normalizes_each_model_to_its_own_median():
    start = dt.datetime(2026, 9, 16, 0, tzinfo=UTC)
    main = [WeatherPeriod(start + dt.timedelta(hours=h), 1.0, 500.0, 20.0) for h in range(24)]

    def member(ghi):
        return [WeatherPeriod(start + dt.timedelta(hours=h), 1.0, ghi, 20.0) for h in range(24)]

    # "bright" runs 2× sunnier than "dim" but has the same relative spread except one 50 % member in "dim".
    members = {f"bright/m{i}": member(g) for i, g in enumerate((1000, 1000, 1000, 900, 1000))}
    members |= {f"dim/m{i}": member(g) for i, g in enumerate((500, 500, 250, 500, 500))}
    bad = pessimistic(main, members, q=0.0)
    assert bad[0].ghi == pytest.approx(250)  # dim's 50 % member, not bright's raw 900
    summary = ensemble_summary(members, 0.0)
    assert summary == {"bright": {"members": 5, "low_vs_median": 0.9}, "dim": {"members": 5, "low_vs_median": 0.5}}


def test_parse_models_and_air_skip_missing():
    data = {"hourly": {"time": ["2026-09-16T13:00", "2026-09-16T14:00"],
                       "shortwave_radiation_ncep_hrrr_conus": [400, None],
                       "shortwave_radiation_gem_hrdps_continental": [None, None]}}
    models = parse_models(data)
    assert list(models) == ["ncep_hrrr_conus"] and len(models["ncep_hrrr_conus"]) == 1
    air = parse_air({"hourly": {"time": ["2026-09-16T13:00", "2026-09-16T14:00"],
                                "aerosol_optical_depth": [0.3, None], "pm2_5": [12.0, None]}})
    assert len(air) == 1 and air[0].aod == 0.3 and air[0].dust is None
    assert air[0].start == dt.datetime(2026, 9, 16, 13, tzinfo=UTC)


def test_model_day_pv_skips_days_a_model_does_not_cover():
    lat, lon = YUMA
    now = dt.datetime(2026, 9, 16, 15, tzinfo=UTC)  # 08:00 local
    expected = week(dt.datetime(2026, 9, 16, 7, tzinfo=UTC), lat, lon, days=3)
    short = [p for p in expected if p.start < dt.datetime(2026, 9, 17, 20, tzinfo=UTC)]  # ends mid-tomorrow
    out = model_day_pv({"short": short, "same": expected}, expected, now, lat, lon, ArrayConfig(), TZ)
    assert set(out["Main"]) == {"today", "tomorrow"} and out["same"] == out["Main"]
    assert set(out["short"]) == {"today"} and out["short"]["today"] == out["Main"]["today"]


# --- planner ---------------------------------------------------------------

def _loads():
    loads = (
        parse_load("Espresso machine", "1200 W, 0.3 h/day in 7-10"),
        parse_load("Dishwasher", "900 W, 1 h/day in 12-15"),
        parse_load("Ice maker", "120 W, 6 h/day in 10-18"),
        parse_load("NAS", "40 W, 18-22"),
        parse_load("Starlink + router", "60 W, 8-17 weekdays, DC"),
    )
    steps = tuple(parse_step(f"{ld.name} → off", f"{ld.name}: off") for ld in loads)
    return LoadModel(BaseLoad(heat_w_per_degc=0), loads, steps, tz=TZ)


def _plan(sky, soc, month=9, loc=YUMA, temp=15.0):
    now = dt.datetime(2026, month, 14, 15, tzinfo=UTC)
    cfg = PlannerConfig(reserve_soc=20, tilt=TiltPlan(tilt_deg=10, tz=TZ))
    wx = week(now - dt.timedelta(hours=now.hour), *loc, sky=sky, temp=temp, days=8)
    return make_plan({"expected": wx}, now, soc, *loc, ArrayConfig(), BatteryConfig(), _loads(),
                     GeneratorConfig(tz=TZ), cfg)


def test_plan_sunny_september_is_ok():
    plan = _plan(sky=1.0, soc=80)
    sc = plan.scenarios["expected"]
    assert plan.status == Status.OK
    assert sc.pv_tomorrow_wh > 4000


def test_plan_gloomy_week_sheds_in_priority_order():
    plan = _plan(sky=0.35, soc=70)
    sc = plan.scenarios["expected"]
    assert plan.status != Status.GENERATOR and max(lv for _, lv in sc.day_levels) > 0
    worst = sc.next_shed["steps"] if sc.next_shed else sc.shed_steps
    assert worst[0] == "Espresso machine → off"
    assert sc.with_plan.min_soc >= 20


def _plan_days(skies, soc, month=11):
    """A plan whose weather changes by day: skies[i] scales day i's clear sky."""
    now = dt.datetime(2026, month, 14, 15, tzinfo=UTC)
    start = now - dt.timedelta(hours=now.hour)
    wx = []
    for i, sky in enumerate(skies):
        wx += week(start + dt.timedelta(days=i), *YUMA, sky=sky, days=1)
    cfg = PlannerConfig(reserve_soc=20, tilt=TiltPlan(tilt_deg=0, tz=TZ))
    lm = _loads()
    plan = make_plan({"expected": wx}, now, soc, *YUMA, ArrayConfig(), BatteryConfig(), lm,
                     GeneratorConfig(tz=TZ), cfg)
    return plan.scenarios["expected"], lm, wx, now, cfg


def test_shedding_waits_until_after_the_last_full_charge():
    # Sunny for three days (the battery fills), then dark: today needs nothing, a later day sheds.
    sc, *_ = _plan_days([1.0, 1.0, 1.0, 0.25, 0.25, 0.25, 0.25, 0.25], soc=90)
    levels = dict(sc.day_levels)
    assert sc.status != Status.GENERATOR
    assert sc.shed_level == 0 and sc.status in (Status.OK, Status.TILT)
    # Today's cycle fills the battery: nothing shed in it. Later cycles that don't quite fill (peak ~96 %) are
    # one stretch, so since 0.14.1 the steps spread over them instead of waiting for the dark days.
    assert levels[min(levels)] == 0
    assert sc.next_shed and sc.next_shed["date"] > min(levels)
    assert sc.with_plan.min_soc >= 20
    assert "No shedding needed today" in advice(sc) or "From " in advice(sc)


def test_per_day_plan_is_minimal():
    # Lowering any one day's level breaks the plan: no day sheds more than it needs (pruning works,
    # including a pre-dawn breach that the evening before covers).
    sc, lm, wx, now, cfg = _plan_days([0.6, 0.3, 0.6, 0.3, 0.6, 0.3, 0.6, 0.3], soc=60)
    assert sc.status != Status.GENERATOR and any(lv for _, lv in sc.day_levels)
    import zoneinfo
    zone = zoneinfo.ZoneInfo(TZ)
    periods = [p for p in wx if p.start + dt.timedelta(hours=p.hours) > now][:cfg.horizon_hours]
    pv = sc.pv_w
    applied = {day: st for (day, _), st in zip(sc.day_levels, sc.day_applied, strict=True)}

    def sim(sets):
        load = [lm.series([p], sets[cycle_day(p.start + dt.timedelta(minutes=30), zone)])[0]
                for p in periods]
        return simulate(periods, 60, pv, load, BatteryConfig(), 20)

    base = sim(applied)
    assert base.min_soc >= 20
    # No applied step can be put back on any day, unless a deeper step cuts the same load anyway.
    for day, st in applied.items():
        for i in st:
            res = sim({**applied, day: st - {i}})
            assert res.min_soc < 20 or res.soc == base.soc, (day, i)


def test_plan_dark_week_needs_generator():
    plan = _plan(sky=0.05, soc=40, month=12)
    sc = plan.scenarios["expected"]
    assert plan.status == Status.GENERATOR
    assert sc.generator_needed and sc.with_plan.generator_hours > 0
    assert sc.with_plan.min_soc >= 20  # starts early enough despite quiet hours
    assert sc.with_plan.generator_first_start is not None
    assert sc.no_action.first_below is not None


def test_plan_december_recommends_tilt():
    plan = _plan(sky=1.0, soc=60, month=12)
    assert plan.scenarios["expected"].tilt_recommended
    assert plan.scenarios["expected"].tilt_gain_wh_per_day > 300


def test_planning_scenario_defaults_to_worst():
    now = dt.datetime(2026, 12, 14, 15, tzinfo=UTC)
    good = week(now - dt.timedelta(hours=15), *YUMA, sky=1.0, days=8)
    bad = week(now - dt.timedelta(hours=15), *YUMA, sky=0.05, days=8)
    plan = make_plan({"expected": good, "bad": bad}, now, 40, *YUMA, ArrayConfig(), BatteryConfig(),
                     _loads(), GeneratorConfig(tz=TZ), PlannerConfig(tilt=TiltPlan(tilt_deg=10, tz=TZ)))
    assert plan.planning_scenario == "bad"
    assert plan.status == Status.GENERATOR


ESPRESSO = "1549 W measured, 0.1 h/day in {} weekdays, needs inverter"


def test_problem_when_duty_window_starts_before_the_inverter():
    lm = LoadModel(BaseLoad(), (parse_load("Inverter", "35 W idle, 8-21, supply"),
                                parse_load("Espresso machine", ESPRESSO.format("7-10")),
                                parse_load("Starlink", "60 W, 24/7, needs inverter"),
                                parse_load("Fan", "16 W, 4 h/day in 6-21, DC")), tz="America/Denver")
    problems = lm.problems()
    assert len(problems) == 1  # always-on AC loads and DC loads are fine
    assert problems[0].startswith("Load 'Espresso machine': 33% of its window (7-10 weekdays)")
    fixed = LoadModel(BaseLoad(), (parse_load("Inverter", "35 W idle, 8-21, supply"),
                                   parse_load("Espresso machine", ESPRESSO.format("8-10"))),
                      tz="America/Denver")
    assert fixed.problems() == []


@pytest.mark.parametrize(("text", "every"), [
    ("900 W, 1 h in 12-15, every other day", 2), ("900 W, 1 h in 12-15, every 3 days", 3),
    ("900 W, 1 h in 12-15, every 3rd day", 3), ("900 W, 1 h in 12-15, twice a week", 3.5),
    ("900 W, 1 h in 12-15, 2x/week", 3.5), ("900 W, 1 h in 12-15, once a week", 7),
    ("900 W, 1 h in 12-15, 3 times per month", 10), ("900 W, 1 h/day in 12-15", 1),
    ("60 W, 24/7, needs inverter", 1), ("900 W, 1 h/day in 12-15 (was every other day)", 1),
])
def test_every_n_days(text, every):
    ld = parse_load("Dishwasher", text)
    assert ld.every_days == pytest.approx(every)
    assert ld.hours_per_day in (1, None)


def test_hours_per_week_and_named_days():
    assert parse_load("Vacuum", "600 W, 3 h/week in 10-16").hours_per_day == pytest.approx(3 / 7)
    mwf = parse_load("Laundry", "500 W, 1 h/day in 12-15, mon wed fri").schedule
    tue = dt.datetime(2026, 9, 15, 13)
    assert [mwf.active(tue + dt.timedelta(days=d)) for d in range(-1, 6)] == [
        True, False, True, False, True, False, False]  # Mon … Sun
    assert mwf.describe() == "12-15 mon wed fri"
    assert parse_load("x", "5 W, 8-17 Mondays and Thursdays").schedule.describe() == "8-17 mon thu"
    wrap = parse_load("x", "5 W, 18-23 fri-sun, 8-17 mon-thu").schedule
    assert wrap.describe() == "18-23 fri sat sun, 8-17 mon tue wed thu"
    assert wrap.active(dt.datetime(2026, 9, 20, 20))  # Sunday evening
    assert not wrap.active(dt.datetime(2026, 9, 20, 10))


def test_every_other_day_halves_the_average_energy():
    daily = LoadModel(BaseLoad(0, 0, 0), (parse_load("Dishwasher", "900 W, 1 h in 12-15, DC"),), tz="UTC")
    alt = LoadModel(BaseLoad(0, 0, 0), (parse_load("Dishwasher", "900 W, 1 h in 12-15, every other day, DC"),),
                    tz="UTC")
    t = dt.datetime(2026, 9, 15, 13, tzinfo=UTC)
    assert daily.power_w(t, 20)[0] == pytest.approx(300)
    assert alt.power_w(t, 20)[0] == pytest.approx(150)
    assert alt.always_on([]) and alt.loads[0].describe() == "12-15, every 2 days"


def test_conditions_parse_current_and_daily():
    import datetime as dt
    from zoneinfo import ZoneInfo

    from core.weather import (
        current_conditions,
        daily_conditions,
        parse_conditions,
        wmo_condition,
    )

    start = dt.datetime(2026, 10, 4, 0, tzinfo=dt.UTC)
    times = [(start + dt.timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M") for i in range(72)]
    data = {"hourly": {"time": times, "temperature_2m": [float(i % 24) for i in range(72)],
                       "weather_code": [0] * 30 + [63] + [3] * 41, "is_day": [0] * 72,
                       "precipitation": [0.5] * 72, "cloud_cover": [None] * 72}}
    hours = parse_conditions(data)
    assert len(hours) == 72 and hours[0].condition == "clear-night" and hours[0].dew_point_c is None
    assert current_conditions(hours, start + dt.timedelta(hours=5, minutes=20)).time.hour == 5
    assert current_conditions(hours, start - dt.timedelta(minutes=1)) is None
    assert current_conditions(hours, start + dt.timedelta(hours=80)) is None
    days = daily_conditions(hours, ZoneInfo("UTC"))
    assert [d.date.day for d in days] == [4, 5, 6]
    assert days[1].code == 63 and wmo_condition(days[1].code) == "rainy"
    assert days[0].temp_max_c == 23.0 and days[0].precip_mm == 12.0 and days[0].cloud_cover is None
    # an old cache without the new variables still parses
    assert parse_conditions({"hourly": {"time": times[:2], "temperature_2m": [1.0, 2.0]}})[0].condition is None


def test_listed_fridge_replaces_the_base_fridge_and_is_flagged():
    base = BaseLoad(baseline_w=40, fridge_w=27, heat_w_per_degc=0)
    noon = dt.datetime(2026, 9, 14, 12, tzinfo=UTC)
    alone = LoadModel(base, (parse_load("Vent fan - front", "16 W, 24/7, DC"),), tz="UTC")
    assert alone.power_w(noon, 10.0)[0] == pytest.approx(40 + 27 + 16)
    assert alone.problems() == []  # 'vent fan' is not the toilet fan
    listed = LoadModel(base, (parse_load("Fridge", "40 W, 24/7, DC"),), tz="UTC")
    assert listed.power_w(noon, 10.0)[0] == pytest.approx(40 + 40)  # once, not 27 + 40
    assert listed.problems()[0].startswith("Load 'Fridge' is the fridge")
    checked_off = LoadModel(base, (parse_load("Fridge", "40 W, 24/7, DC", completed=True),), tz="UTC")
    assert checked_off.power_w(noon, 10.0)[0] == pytest.approx(40 + 27)


def test_listed_baseline_part_is_flagged_not_dropped():
    lm = LoadModel(BaseLoad(), (parse_load("WLED controllers", "4 W, 24/7, DC"),), tz="UTC")
    assert "counted twice" in lm.problems()[0]


def test_generator_runs_merge_hours_and_total_the_plan():
    sc = _plan(sky=0.05, soc=30, month=12).scenarios["expected"]
    assert sc.status == Status.GENERATOR
    runs = generator_runs(sc)
    assert runs and sum(r["hours"] for r in runs) == pytest.approx(sc.with_plan.generator_hours)
    assert sum(r["kwh"] for r in runs) == pytest.approx(sc.with_plan.generator_wh / 1000, abs=0.05 * len(runs))
    assert runs[0]["start"] == sc.with_plan.generator_first_start
    assert all(r["end"] - r["start"] == dt.timedelta(hours=r["hours"]) for r in runs)
    assert all(8 <= r["start"].astimezone(dt.timezone(dt.timedelta(hours=-7))).hour < 20 for r in runs)  # quiet hours


def test_no_generator_runs_when_shedding_is_enough():
    sc = _plan(sky=1.0, soc=80).scenarios["expected"]
    assert generator_runs(sc) == [] and sc.step_total == 5 and sc.shed_steps == []


# --- 'unless full': the inverter overnight only after a full charge ------------------

def _night_model(rule=", 7-21 unless full"):
    loads = (parse_load("Inverter", f"35 W idle, 24/7, supply{rule}"), parse_load("NAS", "40 W, 24/7, needs inverter"))
    steps = (parse_step("Inverter → daytime only", "Inverter: 7-21"), parse_step("Inverter → off", "Inverter: off"))
    return LoadModel(BaseLoad(heat_w_per_degc=0), loads, steps, tz=TZ)


def _night_plan(skies, soc, hour_utc=15, battery=None, lm=None, **cfg):
    """Plan from 2026-11-14 `hour_utc` (15 = 08:00 in Phoenix); skies[i] scales day i's clear sky."""
    now = dt.datetime(2026, 11, 14, hour_utc, tzinfo=UTC)
    start = now - dt.timedelta(hours=now.hour)
    wx = []
    for i, sky in enumerate(skies):
        wx += week(start + dt.timedelta(days=i), *YUMA, sky=sky, days=1)
    config = PlannerConfig(reserve_soc=20, tilt=TiltPlan(tilt_deg=0, tz=TZ), **cfg)
    plan = make_plan({"expected": wx}, now, soc, *YUMA, ArrayConfig(), battery or BatteryConfig(),
                     lm or _night_model(), GeneratorConfig(tz=TZ), config)
    return plan.scenarios["expected"]


def _load_at(sc, local_hour, day=14):
    import zoneinfo
    zone = zoneinfo.ZoneInfo(TZ)
    return next(w for t, w in zip(sc.starts, sc.load_no_action_w, strict=True)  # nights as earned, nothing shed
                if (t.astimezone(zone).day, t.astimezone(zone).hour) == (day, local_hour))


def test_parse_unless_full_keeps_the_normal_schedule():
    ld = parse_load("Inverter", "47 W measured idle, 24/7, supply, 7-21 unless full")
    assert ld.supply and ld.schedule.describe() == "24/7" and ld.unless_full.describe() == "7-21"
    assert parse_load("Inverter", "47 W, 24/7, supply").unless_full is None
    comma = parse_load("Inverter", "47 W, 24/7, supply, 7-21, unless full")
    assert comma.schedule.describe() == "24/7" and comma.unless_full.describe() == "7-21"


def test_night_is_earned_by_a_full_charge_and_the_nas_follows():
    base, inverter_and_nas = 70.0, 35 + 40 / 0.9
    sunny = _night_plan([1.0] * 8, soc=90)
    assert sunny.tonight["on"] and sunny.tonight["reason"].startswith("forecast full at")
    assert _load_at(sunny, 23) == pytest.approx(base + inverter_and_nas)
    assert "Inverter on tonight" in advice(sunny)

    dark = _night_plan([0.2] * 8, soc=60)
    assert not any(n["on"] for n in dark.nights) and dark.tonight["reason"].startswith("not full, peak")
    assert _load_at(dark, 23) == pytest.approx(base)  # inverter off, and the NAS with it
    assert _load_at(dark, 12) == pytest.approx(base + inverter_and_nas)  # daytime as always
    assert "Inverter off tonight" in advice(dark)


def test_full_night_is_refused_when_it_would_breach_the_reserve():
    sc = _night_plan([1.0] * 8, soc=90, battery=BatteryConfig(capacity_wh=1500))
    assert sc.tonight["full"] and not sc.tonight["on"] and "reserve" in sc.tonight["reason"]
    assert _load_at(sc, 23) == pytest.approx(70.0)


def test_measured_full_today_and_last_night_count():
    # 16:00 local on a dull day at 97 %: the simulation from now never reaches full, the morning's charge did.
    skies = [0.2] + [1.0] * 7
    assert not _night_plan(skies, soc=97, hour_utc=23).tonight["on"]
    sc = _night_plan(skies, soc=97, hour_utc=23, full_today=True)
    assert sc.tonight["on"] and sc.tonight["reason"] == "full today"
    # 05:00 local: the night in progress follows yesterday's charge.
    assert _load_at(_night_plan([0.2] * 8, soc=60, hour_utc=12), 5) == pytest.approx(70.0)
    assert _load_at(_night_plan([0.2] * 8, soc=60, hour_utc=12, prev_night_earned=True), 5) > 140


def test_without_unless_full_nothing_changes():
    plain = _night_plan([0.2] * 8, soc=60, lm=_night_model(rule=""))
    assert plain.nights == [] and plain.tonight is None and "tonight" not in advice(plain)
    assert _load_at(plain, 23) == pytest.approx(70 + 35 + 40 / 0.9)


def test_problem_when_a_load_has_watts_but_no_schedule():
    def problems(desc, completed=False):
        lm = LoadModel(BaseLoad(), (parse_load("Heater", desc, completed),), (), tz=TZ)
        return [p for p in lm.problems() if "no hours or schedule" in p]

    assert "2.26 kWh/day" in problems("94 W measured")[0]
    assert not problems("94 W measured", completed=True)
    for ok in ("94 W, 24/7", "94 W, 2 h/day", "94 W, 8-17", "94 W, weekends", "94 W, always", "94 W, off unless full"):
        assert not problems(ok), ok


# --- power level -------------------------------------------------------------

def test_power_level_from_forecast_with_measured_soc_backstop():
    sunny = _night_plan([1.0] * 8, soc=90)
    assert power_level(sunny, sunny, 90, 20)[0] == "surplus"
    by = dict(level_by_day(sunny, sunny))  # before noon the first cycle is yesterday's (it ends at noon)
    assert min(by) == dt.date(2026, 11, 13)
    assert [by[dt.date(2026, 11, 14)], by[dt.date(2026, 11, 15)]] == ["surplus", "normal"]
    # The measured SOC overrides a good forecast, and lets go only 5 points higher.
    assert power_level(sunny, sunny, 29, 20)[0] == "conserve"
    assert power_level(sunny, sunny, 24, 20)[0] == "critical"
    assert power_level(sunny, sunny, 32, 20)[0] == "surplus"
    assert power_level(sunny, sunny, 32, 20, previous="conserve")[0] == "conserve"
    assert power_level(sunny, sunny, 27, 20, previous="critical")[0] == "critical"

    dark = _night_plan([0.2] * 8, soc=60)
    assert dark.generator_needed and power_level(dark, dark, 60, 20)[0] == "critical"
    assert {lv for _, lv in level_by_day(dark, dark)} == {"critical"}


def test_power_level_normal_allows_the_first_two_shed_steps():
    from dataclasses import replace
    sc = _night_plan([1.0] * 8, soc=90, lm=_night_model(rule=""))
    one = replace(sc, shed_steps=["Espresso → off"], day_levels=[(d, 1) for d, _ in sc.day_levels])
    assert power_level(one, one, 60, 20) == ("normal", "skip today: Espresso → off")
    three = replace(sc, shed_steps=["a", "b", "c"], day_levels=[(d, 3) for d, _ in sc.day_levels])
    assert power_level(three, three, 60, 20)[0] == "conserve"
    assert {lv for _, lv in level_by_day(three, three)} == {"conserve"}
    assert power_level(sc, sc, 60, 20) == ("normal", "no shedding needed today")  # no 'unless full': no surplus


def test_scale_step_dims_a_load_last():
    """'Indoor lights: 55 %' keeps the load on its schedule at 55 % of its watts (2026-11-21: lights dim last)."""
    st = parse_step("Indoor lights → 55 %", "Indoor lights: 55 %")
    assert st.load_name == "Indoor lights" and st.scale == pytest.approx(0.55) and not st.schedule.rules
    assert parse_step("NAS → off", "NAS: off").scale is None
    lights = parse_load("Indoor lights", "20 W, 7-22, DC")
    lm = _trailer()
    lm = LoadModel(lm.base, (*lm.loads, lights), (*lm.steps, st), tz="UTC", inverter_efficiency=1.0)
    assert lm.active_steps()[-1].label == "Indoor lights → 55 %"
    day = [WeatherPeriod(dt.datetime(2026, 9, 14, h, tzinfo=UTC), 1.0, 0, 10.0) for h in range(24)]
    n = len(lm.active_steps())
    # Inverter off doesn't touch the DC lights; the last step saves 45 % of their 15 h × 20 W.
    assert sum(lm.series(day, n - 1)) - sum(lm.series(day, n)) == pytest.approx(0.45 * 20 * 15)
    effect = lm.step_effects(day, n)[-1]
    assert effect["step"] == "Indoor lights → 55 %" and effect["saved_wh"] == pytest.approx(135)
    assert effect["also_cuts"] == []



def test_predawn_dip_is_shed_in_one_cycle_with_the_evening_before():
    # 2026-12-14: the live plan said "0 today, 9 tomorrow" every afternoon. A pre-dawn dip fell on tomorrow's
    # calendar day, and the planner raises the latest day first, so it piled steps onto tomorrow (including
    # tomorrow evening's lights, useless for that dip) and today looked fine. Noon-to-noon cycles put this
    # evening, tonight and tomorrow morning under one level: the steps show up now, and nothing after.
    loads = (parse_load("Accent", "60 W, 17-23"), parse_load("Fan a", "40 W, 0-7"),
             parse_load("Fan b", "40 W, 0-7"), parse_load("Fan c", "40 W, 0-7"))
    steps = tuple(parse_step(f"{ld.name} → off", f"{ld.name}: off") for ld in loads)
    lm = LoadModel(BaseLoad(heat_w_per_degc=0, baseline_w=20), loads, steps, tz=TZ)
    now = dt.datetime(2026, 12, 14, 22, tzinfo=UTC)  # 15:00 in Phoenix
    start = now - dt.timedelta(hours=now.hour)
    wx = week(start, *YUMA, sky=0.2, days=1) + week(start + dt.timedelta(days=1), *YUMA, sky=1.0, days=7)
    cfg = PlannerConfig(reserve_soc=20, tilt=TiltPlan(tilt_deg=0, tz=TZ))
    sc = make_plan({"expected": wx}, now, 40, *YUMA, ArrayConfig(), BatteryConfig(), lm,
                   GeneratorConfig(tz=TZ), cfg).scenarios["expected"]
    levels = dict(sc.day_levels)
    assert sc.no_action.min_soc < 20 and sc.with_plan.min_soc >= 20
    assert sc.shed_level == levels[dt.date(2026, 12, 14)] == 3  # was 0 today, 4 (every step) tomorrow
    assert levels[dt.date(2026, 12, 15)] == 0 and sc.next_shed is None
    # The saving is this cycle's (tonight's accent lights, two fans till dawn), not a week's average.
    assert 60 * 6 + 2 * 40 * 7 <= sc.shed_saving_wh_per_day <= 60 * 8 + 2 * 40 * 8


def test_shed_spreads_over_cycles_without_a_full_charge_between():
    # 2026-12-15: the live plan flipped tonight between 0 and 8 every hour while tomorrow stayed at 10. Raising
    # the latest cycle first piled the steps onto tomorrow, and the accent and outdoor lights came on tonight.
    # With no full charge before the breach, tonight's saving counts as much as tomorrow's: spread the steps.
    loads = tuple(parse_load(f"L{i}", "15 W, 6-23") for i in range(6))
    steps = tuple(parse_step(f"{ld.name} → off", f"{ld.name}: off") for ld in loads)
    lm = LoadModel(BaseLoad(heat_w_per_degc=0, baseline_w=20), loads, steps, tz=TZ)
    now = dt.datetime(2026, 12, 15, 2, tzinfo=UTC)  # 19:00 in Phoenix
    start = dt.datetime(2026, 12, 14, 7, tzinfo=UTC)
    wx = (week(start, *YUMA, sky=0.5, days=1) + week(start + dt.timedelta(days=1), *YUMA, sky=0.3, days=2)
          + week(start + dt.timedelta(days=3), *YUMA, sky=1.0, days=6))
    cfg = PlannerConfig(reserve_soc=20, tilt=TiltPlan(tilt_deg=0, tz=TZ))
    sc = make_plan({"expected": wx}, now, 70, *YUMA, ArrayConfig(), BatteryConfig(), lm,
                   GeneratorConfig(tz=TZ), cfg).scenarios["expected"]
    first = [lv for _, lv in sc.day_levels[:3]]  # tonight, tomorrow, the day after: no full charge between
    assert sc.with_plan.min_soc >= 20
    assert sc.shed_level > 0  # was 0 tonight, 3 tomorrow, 6 the day after
    assert min(first) > 0 and max(first) - min(first) <= 1


def _spread_case(held=None, scenarios=("expected",), planning=None):
    """The 2026-12-15 evening case (no full charge for three cycles), optionally with a held level."""
    import zoneinfo

    loads = tuple(parse_load(f"L{i}", "15 W, 6-23") for i in range(6))
    steps = tuple(parse_step(f"{ld.name} → off", f"{ld.name}: off") for ld in loads)
    lm = LoadModel(BaseLoad(heat_w_per_degc=0, baseline_w=20), loads, steps, tz=TZ)
    now = dt.datetime(2026, 12, 15, 2, tzinfo=UTC)  # 19:00 in Phoenix
    start = dt.datetime(2026, 12, 14, 7, tzinfo=UTC)
    wx = (week(start, *YUMA, sky=0.5, days=1) + week(start + dt.timedelta(days=1), *YUMA, sky=0.3, days=2)
          + week(start + dt.timedelta(days=3), *YUMA, sky=1.0, days=6))
    cfg = PlannerConfig(reserve_soc=20, tilt=TiltPlan(tilt_deg=0, tz=TZ), held=held)
    plan = make_plan({name: wx for name in scenarios}, now, 70, *YUMA, ArrayConfig(), BatteryConfig(), lm,
                     GeneratorConfig(tz=TZ), cfg, planning)
    return plan, cycle_day(now, zoneinfo.ZoneInfo(TZ))


def test_held_level_is_not_lowered_within_its_cycle():
    # 2026-12-16: hourly replans moved today's level 7 -> 0 -> 7 and the lights followed. 0.15.0 holds it.
    raw_plan, today = _spread_case()
    raw = raw_plan.scenarios["expected"]
    plan, _ = _spread_case(held=(today, frozenset(range(raw.shed_level + 2))))
    sc = plan.scenarios["expected"]
    assert sc.shed_level == raw.shed_level + 2
    assert sc.with_plan.min_soc >= 20
    later, raw_later = [lv for _, lv in sc.day_levels[1:]], [lv for _, lv in raw.day_levels[1:]]
    assert all(a <= b for a, b in zip(later, raw_later, strict=True))  # today's extra saving can only help later
    # A level held for another cycle (yesterday's) does not carry over: it drops at noon.
    old, _ = _spread_case(held=(today - dt.timedelta(days=1), frozenset(range(raw.shed_level + 2))))
    assert old.scenarios["expected"].shed_level == raw.shed_level


def test_hold_applies_to_the_planning_scenario_only():
    raw_plan, today = _spread_case()
    raw = raw_plan.scenarios["expected"].shed_level
    plan, _ = _spread_case(held=(today, frozenset(range(raw + 2))), scenarios=("expected", "bad_week"),
                           planning="bad_week")
    assert plan.scenarios["bad_week"].shed_level == raw + 2
    assert plan.scenarios["expected"].shed_level == raw


@pytest.mark.parametrize(("text", "flagged"), [
    ("47 W measured, 24/7, DC, 1 h/day in 7-21 unless full", True),  # Jake's NAS line, 2026-12-16
    ("47 W, 24/7, DC, 9-10 unless full", False),
    ("47 W, 24/7, DC, unless full", False),
    ("35 W idle, 24/7, supply, 7-21 unless full", False),
])
def test_unless_full_clause_reports_what_it_cannot_use(text, flagged):
    ld = parse_load("NAS", text)
    lm = LoadModel(BaseLoad(), (ld,), (), tz=TZ)
    assert any("unless full" in p for p in lm.problems()) == flagged


def _put_back_case(held=None):
    """A big late step (300 W) that frees far more than the cheap 8 W step above it uses."""
    import zoneinfo

    loads = (parse_load("Cheap", "8 W, 6-23"), parse_load("Big", "300 W, 8-20"))
    steps = tuple(parse_step(f"{ld.name} → off", f"{ld.name}: off") for ld in loads)
    lm = LoadModel(BaseLoad(heat_w_per_degc=0, baseline_w=20), loads, steps, tz=TZ)
    now = dt.datetime(2026, 12, 15, 2, tzinfo=UTC)
    wx = week(dt.datetime(2026, 12, 14, 7, tzinfo=UTC), *YUMA, sky=0.5, days=9)
    cfg = PlannerConfig(reserve_soc=20, tilt=TiltPlan(tilt_deg=0, tz=TZ), held=held)
    plan = make_plan({"expected": wx}, now, 40, *YUMA, ArrayConfig(), BatteryConfig(), lm,
                     GeneratorConfig(tz=TZ), cfg)
    return plan.scenarios["expected"], cycle_day(now, zoneinfo.ZoneInfo(TZ))


def test_put_back_returns_a_cheap_step_the_deep_one_covers():
    # 2026-12-17: needing 'inverter off' also cut the 8 W accent lights above it, though it freed 1.3 kWh/day.
    sc, today = _put_back_case()
    assert sc.shed_steps == ["Big → off"] and sc.restored == ["Cheap → off"]
    assert sc.shed_level == 1 and sc.with_plan.min_soc >= 20
    # A step held from earlier in the cycle stays applied: no flip back on within the cycle.
    held, _ = _put_back_case(held=(today, frozenset({0, 1})))
    assert held.shed_steps == ["Cheap → off", "Big → off"] and held.restored == []
