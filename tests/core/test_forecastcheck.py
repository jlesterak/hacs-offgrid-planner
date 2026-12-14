import datetime as dt
from zoneinfo import ZoneInfo

from core.forecastcheck import KEEP_DAYS, ForecastCheck, day_net_wh

TZ = ZoneInfo("America/Denver")
CAP = 6000.0


def _at(day, hour):
    return dt.datetime(2026, 12, day, hour, tzinfo=TZ)


def test_records_once_a_day_after_noon_and_scores_whole_past_days():
    fc = ForecastCheck()
    d = dt.date
    # A gloomy bad week: it forecasts losing 1800 Wh a day; the battery really loses 600 (-10 points of 6 kWh).
    forecast = {"bad": {d(2026, 12, 2): -1800.0, d(2026, 12, 3): -1800.0},
                "expected": {d(2026, 12, 2): -300.0, d(2026, 12, 3): -300.0}}
    assert not fc.record(_at(1, 9), forecast)  # before noon: not yet
    assert fc.record(_at(1, 13), forecast)
    assert not fc.record(_at(1, 18), {"bad": {}})  # once per day: the 13:00 one stands
    for day in (2, 3):
        for soc in (50.0, 30.0, 70.0, 40.0):  # first 50, last 40: -10 points
            fc.note_soc(d(2026, 12, day), soc)
    assert fc.actual["2026-12-02"] == [50.0, 40.0]

    s = fc.score(d(2026, 12, 3), CAP)  # 12-03 is not over yet: only lead 1 (12-02) counts
    assert s["bad"] == {"lead_1": {"days": 1, "bias_wh": -1200, "mae_wh": 1200, "below": 0.0}}
    s = fc.score(d(2026, 12, 4), CAP)
    assert s["bad"]["lead_2"] == {"days": 1, "bias_wh": -1200, "mae_wh": 1200, "below": 0.0}
    assert s["expected"]["lead_1"]["bias_wh"] == 300 and s["expected"]["lead_1"]["below"] == 1.0


def test_round_trips_prunes_and_drops_other_formats():
    fc = ForecastCheck()
    fc.note_soc(dt.date(2026, 10, 1), 50.0)
    fc.record(_at(14, 12), {"bad": {dt.date(2026, 12, 15): -500.0}})
    back = ForecastCheck.from_dict(fc.to_dict())
    assert "2026-10-01" not in back.actual  # older than KEEP_DAYS before 12-14
    assert back.issued["2026-12-14"]["bad"] == {"2026-12-15": -500}
    assert KEEP_DAYS >= 30
    old = {"issued": {"2026-12-14": {"bad": {"2026-12-15": [0.0, 23.7]}}}, "actual": {"2026-12-14": [53.2, 53.2]}}
    assert ForecastCheck.from_dict(old).issued == {}  # the first (SOC low/high) format is dropped


def test_day_net_by_local_day():
    starts = [dt.datetime(2026, 12, 15, h, tzinfo=dt.UTC) for h in range(5, 9)]  # 22:00-01:00 local
    out = day_net_wh(starts, [0.0, 0.0, 100.0, 0.0], [50.0, 50.0, 40.0, 40.0], TZ)
    assert out == {dt.date(2026, 12, 14): -100.0, dt.date(2026, 12, 15): 20.0}
