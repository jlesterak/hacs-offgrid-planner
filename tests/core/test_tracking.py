import datetime as dt
from zoneinfo import ZoneInfo

from core.loads import BaseLoad, LoadModel, parse_load
from core.tracking import FURNACE_KEY, Seen, Tracking, schedule_check, split_seen

TZ = ZoneInfo("America/Denver")


def test_seen_clause_is_taken_out_and_does_not_change_the_load():
    rest, seen = split_seen("61 W measured, 7-21, needs inverter, seen binary_sensor.pop_os")
    assert rest == "61 W measured, 7-21, needs inverter" and seen == Seen("binary_sensor.pop_os")
    _, seen = split_seen("47 W idle, 24/7, supply, seen sensor.bnj0b1700y_output_voltage > 100")
    assert seen == Seen("sensor.bnj0b1700y_output_voltage", ">", 100.0)
    a = parse_load("Inverter", "47 W measured idle, 24/7, supply, 7-21 unless full")
    b = parse_load("Inverter", "47 W measured idle, 24/7, supply, 7-21 unless full, seen sensor.x_1700y_v > 100")
    assert b.seen.entity_id == "sensor.x_1700y_v" and b.watts == a.watts == 47
    assert (b.schedule, b.unless_full, b.supply) == (a.schedule, a.unless_full, a.supply)


def test_seen_states():
    s = Seen("light.x")
    assert [s.is_on(x) for x in ("on", "off", "home", "unavailable", "unknown", "3.2", "0")] == \
        [True, False, True, None, None, True, False]
    rest, g = split_seen("47 W idle, 24/7, supply, 7-21 unless full, seen sensor.v > 100 (unavailable = off)")
    assert rest == "47 W idle, 24/7, supply, 7-21 unless full" and g == Seen("sensor.v", ">", 100.0, True)
    assert [g.is_on(x) for x in ("124.4", "unavailable", "unknown")] == [True, False, None]
    assert parse_load("Inverter", "47 W, 24/7, supply, 7-21 unless full, seen sensor.v > 100, unavailable = off"
                      ).unless_full is not None
    v = Seen("sensor.v", ">", 100.0)
    assert [v.is_on(x) for x in ("124.4", "0", "unavailable", "abc")] == [True, False, None, None]


def test_on_time_splits_at_midnight_and_skips_gaps():
    tr = Tracking()
    t = dt.datetime(2026, 12, 14, 23, 0, tzinfo=TZ)
    tr.update("NAS", t, True, TZ)
    for m in range(15, 121, 15):  # 23:00 -> 01:00, on all along, a refresh every 15 min
        tr.update("NAS", t + dt.timedelta(minutes=m), True, TZ)
    assert tr.on_time["NAS"]["2026-12-14"] == [3600.0, 3600.0]
    assert tr.on_time["NAS"]["2026-12-15"] == [3600.0, 3600.0]
    tr.update("NAS", t + dt.timedelta(hours=5), False, TZ)  # 4 h gap (HA down): not counted
    assert tr.on_time["NAS"]["2026-12-15"] == [3600.0, 3600.0]
    tr.update("NAS", t + dt.timedelta(hours=5, minutes=10), True, TZ)
    assert tr.on_time["NAS"]["2026-12-15"] == [3600.0, 4200.0]  # 10 min covered, off
    tr.update("NAS", t + dt.timedelta(hours=5, minutes=20), None, TZ)  # unavailable from here
    tr.update("NAS", t + dt.timedelta(hours=5, minutes=30), True, TZ)
    assert tr.on_time["NAS"]["2026-12-15"] == [4200.0, 4800.0]


def _full_day(tr, key, day, on_h):
    tr.on_time.setdefault(key, {})[day.isoformat()] = [on_h * 3600, 86400.0]


def test_schedule_check_flags_three_days_off():
    tr = Tracking()
    today = dt.date(2026, 12, 15)
    for back, h in ((4, 14.0), (3, 9.0), (2, 8.5), (1, 9.2)):
        _full_day(tr, "NAS", today - dt.timedelta(days=back), h)
    tr.on_time["NAS"]["2026-12-10"] = [3600.0, 3600.0]  # poorly covered: left out
    actual = tr.complete_days("NAS", today, 7, TZ)
    assert [d.day for d, _ in actual] == [11, 12, 13, 14]
    modelled = {d: 14.0 for d, _ in actual}
    c = schedule_check(actual, modelled)
    assert c["off"] and c["days"] == 4 and c["yesterday_h"] == 9.2 and c["modelled_h"] == 14.0
    assert not schedule_check(actual, {d: 9.0 for d, _ in actual})["off"]
    assert schedule_check([], modelled) is None


def test_furnace_fit_from_relay_hours_and_degree_hours():
    tr = Tracking()
    today = dt.date(2026, 12, 15)
    for back in (1, 2):
        day = today - dt.timedelta(days=back)
        _full_day(tr, FURNACE_KEY, day, 3.0)  # 3 h of a 94 W furnace = 282 Wh
        tr.note_degree_hours(day, [3.0] * 24, 15.0)  # 12 °C below 15 all day = 288 °C·h
    assert tr.furnace_fit(today, 94.0, TZ) == (None, 2)  # not enough days yet
    day = today - dt.timedelta(days=3)
    _full_day(tr, FURNACE_KEY, day, 3.0)
    tr.note_degree_hours(day, [3.0] * 24, 15.0)
    fit, days = tr.furnace_fit(today, 94.0, TZ)
    assert days == 3 and fit == round(94 * 9 / (3 * 288), 2)
    tr.note_degree_hours(today, [3.0] * 10, 15.0)  # a partial day is not recorded
    assert today.isoformat() not in tr.degree_h


def test_night_profile_by_local_hour_and_round_trip():
    tr = Tracking()
    tr.note_night_hour("2026-12-14T05:00:00+00:00", 80, 150, 22)
    tr.note_night_hour("2026-12-15T05:00:00+00:00", 60, 150, 22)
    tr.note_night_hour("2026-12-15T12:00:00+00:00", 40, 60, 5)
    back = Tracking.from_dict(tr.to_dict())
    assert back.night_profile() == [{"hour": 22, "measured_w": 70, "modelled_w": 150, "nights": 2},
                                    {"hour": 5, "measured_w": 40, "modelled_w": 60, "nights": 1}]


def test_modelled_hours_follow_the_schedule_supply_and_nights():
    loads = (parse_load("Inverter", "47 W, 24/7, supply, 7-21 unless full"),
             parse_load("NAS", "47 W, 24/7, DC, 7-21 unless full"),
             parse_load("Laptop", "61 W, 7-21, needs inverter"),
             parse_load("Dishwasher", "306 W, 2 h in 12-17, every other day, needs inverter"),
             parse_load("Ice maker", "120 W, 6 h/day in 10-18", completed=True))
    lm = LoadModel(BaseLoad(), loads, (), tz="America/Denver")
    day = dt.date(2026, 12, 15)
    never, always = (lambda d: False), (lambda d: True)
    assert lm.modelled_hours("NAS", day, never) == 14.0
    assert lm.modelled_hours("NAS", day, always) == 24.0
    assert lm.modelled_hours("Laptop", day, never) == 14.0
    assert lm.modelled_hours("Dishwasher", day, never) == 1.0  # 2 h every other day
    assert lm.modelled_hours("Ice maker", day, never) == 0.0
    # Only last night earned: 00:00-07:00 on, then 7-21, evening not earned.
    assert lm.modelled_hours("NAS", day, lambda d: d == day - dt.timedelta(days=1)) == 21.0


def test_modelled_hours_on_dst_days():
    lm = LoadModel(BaseLoad(), (parse_load("Fridge2", "40 W, 24/7, DC"),), (), tz="America/Denver")
    never = lambda d: False  # noqa: E731
    assert lm.modelled_hours("Fridge2", dt.date(2026, 3, 8), never) == 23.0
    assert lm.modelled_hours("Fridge2", dt.date(2026, 11, 1), never) == 25.0
