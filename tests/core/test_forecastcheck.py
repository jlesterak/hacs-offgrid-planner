import datetime as dt
from zoneinfo import ZoneInfo

from core.forecastcheck import KEEP_DAYS, ForecastCheck, day_extremes

TZ = ZoneInfo("America/Denver")


def _at(day, hour):
    return dt.datetime(2026, 12, day, hour, tzinfo=TZ)


def test_records_once_a_day_after_noon_and_scores_whole_past_days():
    fc = ForecastCheck()
    d = dt.date
    # A gloomy bad week: forecasts 10 points under what happens, every day.
    forecast = {"bad": {d(2026, 12, 2): (20.0, 60.0), d(2026, 12, 3): (15.0, 50.0)},
                "expected": {d(2026, 12, 2): (32.0, 72.0), d(2026, 12, 3): (28.0, 66.0)}}
    assert not fc.record(_at(1, 9), forecast)  # before noon: not yet
    assert fc.record(_at(1, 13), forecast)
    assert not fc.record(_at(1, 18), {"bad": {}})  # once per day: the 13:00 one stands
    for day, lo, hi in ((2, 30.0, 70.0), (3, 25.0, 60.0)):
        for soc in (50.0, lo, hi, 40.0):
            fc.note_soc(d(2026, 12, day), soc)
    assert fc.actual["2026-12-02"] == [30.0, 70.0]

    s = fc.score(d(2026, 12, 3))  # 12-03 is not over yet: only lead 1 (12-02) counts
    assert s["bad"] == {"lead_1": {"days": 1, "min_bias": -10.0, "min_mae": 10.0, "max_bias": -10.0, "below": 0.0}}
    s = fc.score(d(2026, 12, 4))
    assert s["bad"]["lead_2"]["days"] == 1 and s["bad"]["lead_2"]["min_bias"] == -10.0
    assert s["expected"]["lead_1"]["min_bias"] == 2.0 and s["expected"]["lead_1"]["below"] == 1.0


def test_round_trips_and_prunes_old_days():
    fc = ForecastCheck()
    fc.note_soc(dt.date(2026, 10, 1), 50.0)
    fc.record(_at(14, 12), {"bad": {dt.date(2026, 12, 15): (20.0, 60.0)}})
    back = ForecastCheck.from_dict(fc.to_dict())
    assert "2026-10-01" not in back.actual  # older than KEEP_DAYS before 12-14
    assert back.issued["2026-12-14"]["bad"] == {"2026-12-15": [20.0, 60.0]}
    assert KEEP_DAYS >= 30


def test_day_extremes_by_local_day():
    starts = [dt.datetime(2026, 12, 15, h, tzinfo=dt.UTC) for h in range(5, 9)]  # 22:00-01:00 local
    out = day_extremes(starts, [40.0, 38.0, 35.0, 36.0], TZ)
    assert out == {dt.date(2026, 12, 14): (38.0, 40.0), dt.date(2026, 12, 15): (35.0, 36.0)}
