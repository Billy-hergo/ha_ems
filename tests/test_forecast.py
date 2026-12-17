"""Tests for ConsumptionHistory persistence and forecasting (forecast.py)."""
from datetime import datetime

from forecast import ConsumptionHistory


def test_forecast_defaults_to_500_without_history(tmp_path):
    h = ConsumptionHistory(path=str(tmp_path / "c.json"))
    now = datetime(2026, 6, 17, 14, 0)
    assert h.forecast_next_24h(now)["2026-06-17T14:00"] == 500.0


def test_forecast_averages_recorded_values(tmp_path):
    h = ConsumptionHistory(path=str(tmp_path / "c.json"))
    now = datetime(2026, 6, 17, 14, 0)
    for w in (800, 900, 1000):
        h.record(now, w)
    assert h.forecast_next_24h(now)["2026-06-17T14:00"] == 900.0


def test_history_survives_reload(tmp_path):
    path = str(tmp_path / "c.json")
    h = ConsumptionHistory(path=path)
    now = datetime(2026, 6, 17, 14, 0)
    for w in (800, 900, 1000):
        h.record(now, w)
    h.save()

    reloaded = ConsumptionHistory(path=path)
    assert reloaded.forecast_next_24h(now)["2026-06-17T14:00"] == 900.0


def test_negative_readings_are_ignored(tmp_path):
    h = ConsumptionHistory(path=str(tmp_path / "c.json"))
    now = datetime(2026, 6, 17, 14, 0)
    h.record(now, -50)
    assert h.forecast_next_24h(now)["2026-06-17T14:00"] == 500.0


# ── Robust forecast: no flat 500 W once there is any history ────────────────

from datetime import timedelta

from forecast import hourly_means_from_history

MON = datetime(2026, 6, 15, 14, 0)   # a Monday


def _day(h, start, watts_by_hour):
    for hour, w in watts_by_hour.items():
        h.record(start.replace(hour=hour, minute=10), w)


def test_other_weekdays_fill_unseen_weekday(tmp_path):
    h = ConsumptionHistory(path=str(tmp_path / "c.json"))
    h.record(MON, 800)                      # only Monday 14:00 is known
    tue = MON + timedelta(days=1)
    assert h.forecast_next_24h(tue)[tue.strftime("%Y-%m-%dT14:00")] == 800.0


def test_unseen_hour_uses_median_of_known_hours(tmp_path):
    h = ConsumptionHistory(path=str(tmp_path / "c.json"))
    _day(h, MON, {1: 200, 2: 300, 3: 250})
    fc = h.forecast_next_24h(MON.replace(hour=0))
    assert fc["2026-06-15T05:00"] == 250.0   # never observed → median, not 500


def test_single_outlier_day_does_not_dominate(tmp_path):
    h = ConsumptionHistory(path=str(tmp_path / "c.json"))
    for d, w in enumerate([300, 320, 4000, 310, 305]):   # one day with a sauna
        h.record(MON.replace(hour=20) + timedelta(days=d), w)
    fc = h.forecast_next_24h(MON + timedelta(days=5))
    assert 290 <= fc[(MON + timedelta(days=5)).strftime("%Y-%m-%dT20:00")] <= 330


def test_weekday_pattern_gains_weight(tmp_path):
    h = ConsumptionHistory(path=str(tmp_path / "c.json"))
    for week in range(3):
        for d in range(7):
            w = 2000 if d == 0 else 400        # Mondays are laundry day
            h.record(MON.replace(hour=10) + timedelta(days=7 * week + d), w)
    next_mon = (MON + timedelta(days=21)).replace(hour=10)
    v = h.forecast_next_24h(next_mon)[next_mon.strftime("%Y-%m-%dT10:00")]
    assert v == 2000.0                         # the Monday routine is learned


def test_compaction_keeps_forecast(tmp_path):
    h = ConsumptionHistory(path=str(tmp_path / "c.json"))
    for m in range(60):
        h.record(MON.replace(minute=m), 600 + (m % 3) * 100)
    before = h.forecast_next_24h(MON)
    h.compact(now=MON + timedelta(hours=2))
    assert sum(len(v) for v in h._data.values()) == 1
    assert h.forecast_next_24h(MON) == before


def test_record_hour_mean_skips_hours_recorded_live(tmp_path):
    h = ConsumptionHistory(path=str(tmp_path / "c.json"))
    hour = (datetime.now() - timedelta(days=2)).replace(minute=0, second=0, microsecond=0)
    h.record(hour.replace(minute=20), 700)
    assert h.record_hour_mean(hour, 9999) is False
    assert h.record_hour_mean(hour + timedelta(hours=1), 450) is True
    assert h.record_hour_mean(hour + timedelta(hours=1), 450) is False   # no duplicate


def test_hourly_means_are_time_weighted():
    states = [
        {"state": "1.0", "last_changed": "2026-06-15T10:00:00", "attributes": {"unit_of_measurement": "kW"}},
        {"state": "3.0", "last_changed": "2026-06-15T10:45:00"},
        {"state": "unavailable", "last_changed": "2026-06-15T11:00:00"},
        {"state": "0.5", "last_changed": "2026-06-15T11:50:00"},
    ]
    means = hourly_means_from_history(states, now=datetime(2026, 6, 15, 12, 30), unit_factor=1000)
    assert means[datetime(2026, 6, 15, 10)] == 1500.0     # 45 min @1 kW + 15 min @3 kW
    assert datetime(2026, 6, 15, 11) not in means          # only 10 min of valid data
    assert datetime(2026, 6, 15, 12) not in means          # current hour is incomplete


from datetime import date

from forecast import day_kind, public_holidays


def test_belgian_holidays():
    hol = public_holidays(2026, "BE")
    assert date(2026, 4, 6) in hol      # Easter Monday
    assert date(2026, 5, 14) in hol     # Ascension
    assert date(2026, 7, 21) in hol     # national day
    assert day_kind(date(2026, 5, 14)) == "sunday"
    assert day_kind(date(2026, 5, 16)) == "saturday"
    assert day_kind(date(2026, 5, 13)) == "workday"


def test_public_holiday_forecast_like_a_sunday(tmp_path):
    h = ConsumptionHistory(path=str(tmp_path / "c.json"))
    d0 = datetime(2026, 4, 13, 12, 0)                    # Monday
    for d in range(28):
        day = d0 + timedelta(days=d)
        h.record(day, 1200 if day.weekday() == 6 else 300)   # family lunch on Sundays
    ascension = datetime(2026, 5, 14, 12, 0)             # a Thursday, public holiday
    assert h.forecast_next_24h(ascension)["2026-05-14T12:00"] == 1200.0
    normal_thu = datetime(2026, 5, 21, 12, 0)
    assert h.forecast_next_24h(normal_thu)["2026-05-21T12:00"] == 300.0


def test_last_year_same_season_beats_older_recent_data(tmp_path):
    h = ConsumptionHistory(path=str(tmp_path / "c.json"))
    for d in range(30):                                  # last December: heat pump
        h.record(datetime(2025, 11, 25, 7, 0) + timedelta(days=d), 1500)
    for d in range(30):                                  # September: mild
        h.record(datetime(2026, 9, 1, 7, 0) + timedelta(days=d), 400)
    target = datetime(2026, 12, 10, 7, 0)                # gap since October
    assert h.forecast_next_24h(target)["2026-12-10T07:00"] == 1500.0


# ── Self-improvement: backtest, tuning, intra-day correction ────────────────

from forecast import ForecastParams


def _fill(h, start, days, fn):
    for d in range(days):
        for hr in range(24):
            t = start + timedelta(days=d, hours=hr)
            h._data[t.weekday() * 24 + t.hour].append((t.timestamp() + 1800, fn(t)))


def test_backtest_needs_a_week_of_data(tmp_path):
    h = ConsumptionHistory(path=str(tmp_path / "c.json"))
    _fill(h, datetime(2026, 6, 1), 3, lambda t: 300)
    assert h.backtest(ForecastParams(), now=datetime(2026, 6, 4)) is None


def test_tune_adapts_to_a_change_of_habits(tmp_path):
    # A new appliance doubles consumption 20 days ago: a shorter memory
    # follows the change faster than the default 3 weeks.
    h = ConsumptionHistory(path=str(tmp_path / "c.json"))
    start = datetime(2026, 3, 2)
    _fill(h, start, 70, lambda t: 300 if (t - start).days < 50 else 600)
    now = start + timedelta(days=70)
    acc = h.tune(now)
    assert acc["error_pct"] < acc["error_before_pct"]
    assert h.params.recency_days < 21


def test_tuned_model_survives_reload(tmp_path):
    path = str(tmp_path / "c.json")
    h = ConsumptionHistory(path=path)
    h.params = ForecastParams(recency_days=7.0)
    h.accuracy = {"error_pct": 12.0}
    h.record(datetime(2026, 6, 1, 10), 300)
    h.save()
    r = ConsumptionHistory(path=path)
    assert r.params.recency_days == 7.0 and r.accuracy["error_pct"] == 12.0


def test_intraday_correction_follows_today(tmp_path):
    h = ConsumptionHistory(path=str(tmp_path / "c.json"))
    start = datetime(2026, 6, 1)
    _fill(h, start, 14, lambda t: 400)
    today = start + timedelta(days=14)
    for hr in range(9, 12):                      # guests: double consumption
        h.record(today.replace(hour=hr, minute=30), 800)
    fc = h.forecast_next_24h(today.replace(hour=12))
    assert fc["2026-06-15T12:00"] > 700          # follows today's level now
    assert fc["2026-06-16T08:00"] < 450          # back to normal tomorrow
