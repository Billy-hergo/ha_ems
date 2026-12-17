"""
Solar production forecast, consumption history and solar self-calibration for HA EMS.

Solar forecast: Forecast.Solar API (free, no API key required).
  GET https://api.forecast.solar/estimate/{lat}/{lon}/{dec}/{az}/{kwp}
  dec = panel tilt 0-90° (0=horizontal, 90=vertical)
  az  = azimuth -180..180 from south (0=south, -90=east, 90=west)

Consumption history: rolling ~13-month buffer (bootstrapped from HA's
long-term statistics), forecast per hour as a similarity-weighted median over
past days: recency, weekday habits, workday/weekend/holiday, and season.
"""
from __future__ import annotations

import json
import logging
import math
import os
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta

_LOGGER = logging.getLogger(__name__)
FORECAST_SOLAR_BASE = "https://api.forecast.solar/estimate"
CONSUMPTION_PATH = "/data/consumption_history.json"
DEFAULT_CONSUMPTION_W = 500.0   # used only when there is no history at all
HISTORY_DAYS = 400              # > 1 year, so last year's season is known
SEASON_MIN_AGE = 180     # only days at least this old vote through the season term

# Intra-day correction
INTRADAY_HOURS = 3       # compare the last N finished hours of today
INTRADAY_FADE_H = 4.0    # the correction fades out over the next hours
INTRADAY_MIN_W = 150.0   # ignore when the compared forecast is tiny
INTRADAY_MIN_RATIO = 0.5
INTRADAY_MAX_RATIO = 2.0

# Self-tuning
BACKTEST_DAYS = 28
TUNE_MIN_GAIN = 1.0      # % relative error reduction needed to change a setting


@dataclass(frozen=True)
class ForecastParams:
    """How much each similarity criterion counts (tuned per house)."""
    recency_days: float = 21.0      # e-folding time of the recency weight
    same_kind: float = 0.15         # weight of another day of the same kind
    other_kind: float = 0.05        # weight of a different kind of day
    season_weight: float = 0.7      # last year's same season vs. yesterday
    season_width_days: float = 20.0 # how close in the year it must be

    @classmethod
    def from_dict(cls, d: dict) -> "ForecastParams":
        known = {k: float(v) for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**known)


TUNE_GRID = {
    "recency_days": [7.0, 14.0, 21.0, 42.0, 90.0],
    "same_kind": [0.05, 0.15, 0.4, 0.8],
    "other_kind": [0.01, 0.05, 0.2],
    "season_weight": [0.2, 0.7, 2.0],
    "season_width_days": [10.0, 20.0, 40.0],
}

SOLAR_CALIB_PATH = "/data/solar_calibration.json"
CALIB_ALPHA = 0.15        # EMA learning rate (slow, robust to noisy days)
CALIB_MIN_FC_W = 100      # ignore hours where the forecast is essentially night
CALIB_MIN_RATIO = 0.2     # clamp the per-hour correction to a sane band
CALIB_MAX_RATIO = 3.0
# Only update the long-term per-hour factors (structural shading) when today
# looks like a clear-sky day.  Cloudy days have a low weather residual that
# would contaminate the shading signal, so we skip the EMA update for them.
CALIB_CLEAR_SKY_MIN = 0.80  # residual >= this → day is clear enough to learn from
# Intra-day (weather) residual: how today's real production compares to what
# the calibrated forecast predicted for the daylight hours already elapsed.
# Applied to the remaining hours of *today* so a cloudy/sunny day is tracked
# in real time instead of waiting for the slow per-hour EMA to catch up.
TODAY_MIN_EXP_WH = 300.0  # need some meaningful elapsed daylight before trusting it
TODAY_MIN_RATIO = 0.3
TODAY_MAX_RATIO = 1.8


def solar_window(lat: float, lon: float, dt: "datetime | None" = None) -> tuple[float, float]:
    """Return (sunrise_hour, sunset_hour) in local *wall-clock* hours for `dt`
    (defaults to today) using the standard approximate formula (±5 min accuracy).

    Both values are in [0, 24).  Returns (6.0, 20.0) if lat/lon are not set.
    """
    if lat == 0.0 and lon == 0.0:
        return 6.0, 20.0
    if dt is None:
        from datetime import date
        dt = datetime.combine(date.today(), datetime.min.time())
    # Day-of-year
    n = dt.timetuple().tm_yday
    # Declination (degrees)
    decl = 23.45 * math.sin(math.radians((360 / 365) * (n - 81)))
    # Hour-angle at sunrise (degrees) — standard formula
    cos_ha = -(math.tan(math.radians(lat)) * math.tan(math.radians(decl)))
    cos_ha = max(-1.0, min(1.0, cos_ha))   # clamp for polar edge cases
    ha = math.degrees(math.acos(cos_ha))   # in [0, 180]
    # UTC hours of sunrise/sunset
    sr_utc = 12.0 - ha / 15.0
    ss_utc = 12.0 + ha / 15.0
    # Approximate local offset via longitude (UTC+lon/15), ignoring DST.
    # Good enough for the purpose of "don't call the API at 03:00".
    tz_offset = lon / 15.0
    return sr_utc + tz_offset, ss_utc + tz_offset


def is_daylight(lat: float, lon: float, dt: "datetime | None" = None, margin_h: float = 0.5) -> bool:
    """True if `dt` (default: now) is within the solar window (with `margin_h` buffer)."""
    if dt is None:
        dt = datetime.now()
    sr, ss = solar_window(lat, lon, dt)
    h = dt.hour + dt.minute / 60.0
    return (sr - margin_h) <= h <= (ss + margin_h)


async def fetch_solar_forecast(
    lat: float, lon: float, tilt: int, azimuth: int, kwp: float
) -> dict:
    """
    Fetch hourly PV production forecast (W) from Forecast.Solar.
    Returns {hour_key: watts} e.g. {"2024-06-15T10:00": 3500.0}.
    Returns {} if parameters are not configured or on error.
    """
    if kwp <= 0 or (lat == 0.0 and lon == 0.0):
        return {}

    url = f"{FORECAST_SOLAR_BASE}/{lat}/{lon}/{tilt}/{azimuth}/{kwp}"
    _LOGGER.info("Fetching solar forecast: %s", url)

    try:
        import httpx
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(url)
        if resp.status_code == 429:
            _LOGGER.warning("Forecast.Solar rate-limited (429) — will retry next cycle")
            return {}
        if resp.status_code != 200:
            _LOGGER.warning("Forecast.Solar HTTP %s", resp.status_code)
            return {}
        data = resp.json()
        # result.watts: {"2024-06-15 08:00:00": 1230, ...}
        watts = data.get("result", {}).get("watts", {})
        hourly: dict = {}
        for ts_str, w in watts.items():
            try:
                dt = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
                hourly[dt.strftime("%Y-%m-%dT%H:00")] = float(w)
            except (ValueError, KeyError):
                pass
        _LOGGER.info("Solar forecast: %d hourly values", len(hourly))
        return hourly
    except Exception as exc:
        _LOGGER.error("Forecast.Solar error: %s", exc)
        return {}


class ConsumptionHistory:
    """
    Rolling buffer (~13 months) of house consumption, keyed by hour-of-week.
    Finished hours are compacted to their mean on save, so a full year is
    ~9 000 entries. Bootstrapped from HA's long-term statistics.
    """

    def __init__(self, max_days: int = HISTORY_DAYS, path: str = CONSUMPTION_PATH,
                 country: str = "BE"):
        self._max_days = max_days
        self._path = path
        self.country = country            # for public holidays
        self.params = ForecastParams()    # tuned nightly on this house's data
        self.accuracy: dict = {}          # last backtest: error %, days, date
        # hour_of_week (0..167) -> list[(epoch_float, watts)]
        self._data: dict[int, list] = defaultdict(list)
        self._load()

    # ── Persistence ───────────────────────────────────────────────────────────

    def _load(self) -> None:
        if not self._path or not os.path.exists(self._path):
            return
        try:
            with open(self._path) as f:
                raw = json.load(f)
            model = raw.pop("_model", None)
            if isinstance(model, dict):
                self.params = ForecastParams.from_dict(model.get("params") or {})
                self.accuracy = model.get("accuracy") or {}
            for k, entries in raw.items():
                # JSON keys are strings; convert back to int hour-of-week
                self._data[int(k)] = [(float(e), float(w)) for e, w in entries]
            _LOGGER.info("Consumption history loaded: %d buckets",
                         sum(len(v) for v in self._data.values()))
        except Exception as exc:
            _LOGGER.error("Failed to load consumption history: %s", exc)
            self._data = defaultdict(list)

    def compact(self, now: datetime | None = None) -> None:
        """Replace the raw samples of each finished hour by their mean.

        The forecast only uses per-hour means, so this is lossless for it and
        keeps a year of history at ~9 000 entries instead of ~500 000.
        """
        cur_hour = (now or datetime.now()).replace(minute=0, second=0, microsecond=0).timestamp()
        for key, entries in self._data.items():
            groups: dict = defaultdict(list)
            keep = []
            for e, w in entries:
                h0 = e - (e % 3600) if e < cur_hour else None
                if h0 is None:
                    keep.append((e, w))
                else:
                    groups[h0].append(w)
            # epoch % 3600 is a full hour in every whole-hour-offset time zone
            merged = [(h0 + 1800, round(sum(ws) / len(ws), 1)) for h0, ws in groups.items()]
            self._data[key] = sorted(merged + keep)

    def save(self) -> None:
        if not self._path:
            return
        self.compact()
        try:
            data = {str(k): v for k, v in self._data.items() if v}
            data["_model"] = {"params": asdict(self.params), "accuracy": self.accuracy}
            with open(self._path, "w") as f:
                json.dump(data, f)
        except Exception as exc:
            _LOGGER.error("Failed to save consumption history: %s", exc)

    def record(self, ts: datetime, watts: float) -> None:
        """Record a consumption reading."""
        if watts is None or watts < 0:
            return
        key = ts.weekday() * 24 + ts.hour  # 0..167
        epoch = ts.timestamp()
        self._data[key].append((epoch, watts))
        # Trim entries older than max_days
        cutoff = (ts - timedelta(days=self._max_days)).timestamp()
        self._data[key] = [(e, w) for e, w in self._data[key] if e >= cutoff]
        # Hard cap
        if len(self._data[key]) > self._max_days * 120:
            self._data[key] = self._data[key][-self._max_days * 120:]

    def record_hour_mean(self, hour_start: datetime, watts: float) -> bool:
        """Record an hourly mean imported from HA's recorder history.

        Skipped when live samples already exist for that hour (the live data is
        more detailed) or when this hour was already imported.
        """
        if watts is None or watts < 0:
            return False
        key = hour_start.weekday() * 24 + hour_start.hour
        t0 = hour_start.timestamp()
        t1 = t0 + 3600
        if any(t0 <= e < t1 for e, _ in self._data.get(key, [])):
            return False
        cutoff = (datetime.now() - timedelta(days=self._max_days)).timestamp()
        if t0 < cutoff:
            return False
        self._data[key].append((t0 + 1800, float(watts)))
        self._data[key].sort()
        return True

    # ── Forecast ──────────────────────────────────────────────────────────────

    def _daily_means(self, key: int) -> list:
        """[(date, mean_watts)] for one hour-of-week bucket, one entry per day."""
        days: dict = defaultdict(list)
        for epoch, w in self._data.get(key, []):
            days[datetime.fromtimestamp(epoch).date()].append(w)
        return [(d, sum(ws) / len(ws)) for d, ws in sorted(days.items())]

    def _obs_by_hour(self) -> dict:
        """hour of day -> [(date, mean W)] over the whole history."""
        by_hour: dict = defaultdict(list)
        for key in range(168):
            for d, m in self._daily_means(key):
                by_hour[key % 24].append((d, m))
        return by_hour

    def _estimate(self, obs: list, target: date, params: "ForecastParams",
                  before: date | None = None) -> float | None:
        """Weighted median of the observations (optionally only before a date)."""
        pairs = [(m, _similarity(d, target, self.country, params))
                 for d, m in obs if before is None or d < before]
        return _weighted_median(pairs) if pairs else None

    def forecast_next_24h(self, now: datetime) -> dict:
        """
        Return {hour_key: watts} for the next 24 hours.

        Every past day observed at the same hour of day "votes" for the
        forecast with a weight that reflects how similar that day is to the
        target day (see `_similarity`): recent days, the same weekday (habits),
        the same kind of day (workday / Saturday / Sunday-or-holiday) and, from
        one year back, the same time of year (season). The forecast is the
        weighted **median** of those votes, so one unusual day never dominates.
        How much each criterion counts is tuned nightly on this house's own
        history (`tune`).

        Intra-day correction: when the last hours of today ran above or below
        their forecast (guests, home office, away), the next hours are scaled
        by that ratio, fading out over a few hours.

        Hours never observed use the median of all observed hours;
        DEFAULT_CONSUMPTION_W is used only when there is no history at all.
        """
        by_hour = self._obs_by_hour()
        all_means = [m for obs in by_hour.values() for _, m in obs]
        overall = _median(all_means) if all_means else DEFAULT_CONSUMPTION_W
        ratio = self._today_ratio(now, by_hour)

        result = {}
        for h in range(24):
            future = now + timedelta(hours=h)
            est = self._estimate(by_hour.get(future.hour, []), future.date(), self.params)
            if est is None:
                est = overall
            if ratio is not None:
                est *= 1.0 + (ratio - 1.0) * math.exp(-h / INTRADAY_FADE_H)
            result[future.strftime("%Y-%m-%dT%H:00")] = round(est, 1)
        return result

    def _today_ratio(self, now: datetime, by_hour: dict) -> float | None:
        """Actual / forecast over the last finished hours of today."""
        today = now.date()
        actual = forecast = 0.0
        for back in range(1, INTRADAY_HOURS + 1):
            t = now - timedelta(hours=back)
            if t.date() != today:
                break
            obs = by_hour.get(t.hour, [])
            act = [m for d, m in obs if d == today]
            est = self._estimate(obs, today, self.params, before=today)
            if act and est:
                actual += act[0]
                forecast += est
        if forecast < INTRADAY_MIN_W:
            return None
        return min(INTRADAY_MAX_RATIO, max(INTRADAY_MIN_RATIO, actual / forecast))

    # ── Self-evaluation & tuning ──────────────────────────────────────────────

    def backtest(self, params: "ForecastParams", now: datetime | None = None,
                 days: int = BACKTEST_DAYS, by_hour: dict | None = None) -> float | None:
        """Day-ahead forecast error over the last `days` full days.

        Each past day is forecast using only the data recorded before it, then
        compared with what really happened. Returns the weighted absolute
        percentage error (Σ|forecast − actual| / Σ actual, in %), or None when
        there is not enough history.
        """
        by_hour = by_hour if by_hour is not None else self._obs_by_hour()
        today = (now or datetime.now()).date()
        start = today - timedelta(days=days)
        err = tot = 0.0
        n = 0
        for hour, obs in by_hour.items():
            for d, actual in obs:
                if not (start <= d < today):
                    continue
                est = self._estimate(obs, d, params, before=d)
                if est is None:
                    continue
                err += abs(est - actual)
                tot += actual
                n += 1
        if n < 24 * 7 or tot <= 0:       # at least a week of hours to judge
            return None
        return 100.0 * err / tot

    def tune(self, now: datetime | None = None) -> dict:
        """Pick the forecast settings that best predict *this* house.

        Coordinate descent over a few candidate values per setting, judged by
        `backtest` on the last 4 weeks. A new setting is kept only when it
        lowers the error by at least TUNE_MIN_GAIN %, so the model does not
        jump around on noise. Records the resulting accuracy.
        """
        now = now or datetime.now()
        by_hour = self._obs_by_hour()
        best = self.params
        best_err = self.backtest(best, now, by_hour=by_hour)
        if best_err is None:
            return self.accuracy
        baseline = best_err
        for name, values in TUNE_GRID.items():
            for v in values:
                cand = replace(best, **{name: v})
                if cand == best:
                    continue
                e = self.backtest(cand, now, by_hour=by_hour)
                if e is not None and e < best_err * (1 - TUNE_MIN_GAIN / 100.0):
                    best, best_err = cand, e
        self.params = best
        days_scored = len({d for obs in by_hour.values() for d, _ in obs
                           if now.date() - timedelta(days=BACKTEST_DAYS) <= d < now.date()})
        self.accuracy = {
            "error_pct": round(best_err, 1),
            "error_before_pct": round(baseline, 1),
            "days": days_scored,
            "tuned_at": now.isoformat(timespec="minutes"),
        }
        _LOGGER.info("Consumption forecast tuned: error %.1f%% (was %.1f%%) params=%s",
                     best_err, baseline, asdict(best))
        return self.accuracy

    @property
    def days_recorded(self) -> int:
        """Number of distinct days with at least one reading."""
        return len({datetime.fromtimestamp(e).date()
                    for v in self._data.values() for e, _ in v})

    @property
    def has_enough_data(self) -> bool:
        """True once at least one full day of readings is available."""
        return len({k % 24 for k, v in self._data.items() if v}) >= 24


# ── Similarity between a past day and the day being forecast ────────────────

_KIND_CACHE: dict = {}


def day_kind(d: date, country: str = "BE") -> str:
    """'workday', 'saturday' or 'sunday' (Sundays and public holidays)."""
    key = (d, country)
    k = _KIND_CACHE.get(key)
    if k is None:
        if d.weekday() == 6 or d in public_holidays(d.year, country):
            k = "sunday"
        elif d.weekday() == 5:
            k = "saturday"
        else:
            k = "workday"
        _KIND_CACHE[key] = k
    return k


def _similarity(past: date, target: date, country: str = "BE",
                p: ForecastParams = ForecastParams()) -> float:
    age = abs((target - past).days)
    w_time = math.exp(-age / p.recency_days)
    if age >= SEASON_MIN_AGE:
        doy = abs(past.timetuple().tm_yday - target.timetuple().tm_yday)
        doy = min(doy, 365 - doy)
        w_time += p.season_weight * math.exp(-(doy / p.season_width_days) ** 2)
    w_time = max(w_time, 1e-4)   # an old day still counts if it is all we have
    k_past, k_target = day_kind(past, country), day_kind(target, country)
    if k_past == k_target and (k_past == "sunday" or past.weekday() == target.weekday()):
        w_type = 1.0
    elif k_past == k_target:
        w_type = p.same_kind
    else:
        w_type = p.other_kind
    return w_time * w_type


def _weighted_median(pairs: list) -> float:
    pairs = sorted(p for p in pairs if p[1] > 0)
    if not pairs:
        return DEFAULT_CONSUMPTION_W
    half = sum(w for _, w in pairs) / 2.0
    acc = 0.0
    for v, w in pairs:
        acc += w
        if acc >= half:
            return v
    return pairs[-1][0]


def _easter(year: int) -> date:
    """Gregorian Easter Sunday (anonymous algorithm)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


_HOLIDAY_CACHE: dict = {}


def public_holidays(year: int, country: str = "BE") -> set:
    """National public holidays (days off for most households)."""
    key = (year, country)
    if key in _HOLIDAY_CACHE:
        return _HOLIDAY_CACHE[key]
    e = _easter(year)
    easter_mon, ascension, whit_mon = (e + timedelta(days=1), e + timedelta(days=39),
                                       e + timedelta(days=50))
    fixed = {
        "BE": [(1, 1), (5, 1), (7, 21), (8, 15), (11, 1), (11, 11), (12, 25)],
        "FR": [(1, 1), (5, 1), (5, 8), (7, 14), (8, 15), (11, 1), (11, 11), (12, 25)],
        "NL": [(1, 1), (4, 27), (12, 25), (12, 26)],
        "DE": [(1, 1), (5, 1), (10, 3), (12, 25), (12, 26)],
    }.get(country, [(1, 1), (5, 1), (12, 25), (12, 26)])
    days = {date(year, mth, dd) for mth, dd in fixed}
    days |= {easter_mon, ascension, whit_mon}
    if country == "DE":
        days.add(e - timedelta(days=2))          # Good Friday
    _HOLIDAY_CACHE[key] = days
    return days


def _median(values: list) -> float:
    vals = sorted(values)
    n = len(vals)
    mid = n // 2
    return vals[mid] if n % 2 else (vals[mid - 1] + vals[mid]) / 2.0


def hourly_means_from_history(states: list, now: datetime,
                              unit_factor: float = 1.0,
                              min_coverage_s: float = 1800) -> dict:
    """Time-weighted hourly means from a HA recorder state history.

    `states` is one entity's list from /api/history/period (each item has a
    `state` and `last_changed`, or the compact `s` / `lc`). Each value holds
    until the next change. Returns {naive local hour start: watts} for the
    complete hours before `now` that are covered for at least
    `min_coverage_s` seconds (unavailable/unknown periods are not counted).
    """
    points = []
    for st in states:
        raw = st.get("state", st.get("s"))
        ts = st.get("last_changed") or st.get("lc") or st.get("last_updated") or st.get("lu")
        if ts is None:
            continue
        try:
            if isinstance(ts, (int, float)):
                t = datetime.fromtimestamp(float(ts))
            else:
                t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
                if t.tzinfo is not None:
                    t = t.astimezone().replace(tzinfo=None)
        except (ValueError, TypeError):
            continue
        try:
            val = float(raw) * unit_factor
        except (ValueError, TypeError):
            val = None            # unavailable / unknown: a gap
        points.append((t, val))
    points.sort(key=lambda p: p[0])

    end_limit = now.replace(minute=0, second=0, microsecond=0)
    acc: dict = defaultdict(lambda: [0.0, 0.0])   # hour -> [sum(w·s), seconds]
    for i, (t, val) in enumerate(points):
        if val is None or val < 0:
            continue
        t_end = points[i + 1][0] if i + 1 < len(points) else now
        t_end = min(t_end, end_limit)
        cur = t
        while cur < t_end:
            hour = cur.replace(minute=0, second=0, microsecond=0)
            nxt = min(hour + timedelta(hours=1), t_end)
            secs = (nxt - cur).total_seconds()
            acc[hour][0] += val * secs
            acc[hour][1] += secs
            cur = nxt
    return {h: ws / secs for h, (ws, secs) in acc.items() if secs >= min_coverage_s}


class SolarCalibration:
    """Learns a per-(hour-of-day, month) correction factor between the generic
    Forecast.Solar prediction and *this house's* actual PV production.

    Using 24 × 12 = 288 cells instead of 24 captures two real-world effects:

    1. **Sun position**: the solar elevation angle at, say, 08:00 is ~10° in
       December and ~35° in June at 51 °N.  A roof ridge or neighbour that
       blocks the panel at low angles causes no shading in summer.

    2. **Deciduous trees**: a large tree to the south-east can cut production
       by 60 % in August (full foliage) while barely affecting February.

    The EMA (alpha=0.15, ~15–20 clear days per cell to converge) is updated
    only on clear-sky days (weather residual ≥ CALIB_CLEAR_SKY_MIN) so clouds
    don't contaminate the structural shading signal.
    """

    # JSON key format for a (hour, month) cell: "HH-MM" e.g. "08-06"
    @staticmethod
    def _key(hour: int, month: int) -> str:
        return f"{hour:02d}-{month:02d}"

    @staticmethod
    def _parse_key(k: str) -> tuple[int, int] | None:
        parts = k.split("-")
        if len(parts) == 2:
            try:
                return int(parts[0]), int(parts[1])
            except ValueError:
                pass
        return None

    def __init__(self, path: str = SOLAR_CALIB_PATH, alpha: float = CALIB_ALPHA):
        self._path = path
        self._alpha = alpha
        self._factors: dict[str, float] = {}   # "HH-MM" -> factor
        self._cur = {"hour": None, "month": None, "date": None, "sum": 0.0, "n": 0, "fc": 0.0}
        self._today = {"date": None, "act": 0.0, "exp": 0.0}
        self._load()

    def _load(self) -> None:
        if not self._path or not os.path.exists(self._path):
            return
        try:
            with open(self._path) as f:
                raw = json.load(f)
            raw_factors = raw.get("factors", {})
            # Migration: old format used plain int keys "0"–"23" (hour only).
            # Spread each old factor across all 12 months as a starting point.
            migrated = 0
            for k, v in raw_factors.items():
                if "-" in str(k):
                    self._factors[str(k)] = float(v)
                else:
                    try:
                        h = int(k)
                        for m in range(1, 13):
                            cell = self._key(h, m)
                            if cell not in self._factors:
                                self._factors[cell] = float(v)
                                migrated += 1
                    except ValueError:
                        pass
            td = raw.get("today")
            if isinstance(td, dict) and td.get("date"):
                self._today = {"date": td["date"], "act": float(td.get("act", 0.0)),
                               "exp": float(td.get("exp", 0.0))}
            cells = len(self._factors)
            if migrated:
                _LOGGER.info("Solar calibration migrated %d old-format factors → %d cells", migrated, cells)
            else:
                _LOGGER.info("Solar calibration loaded: %d cells (hour×month)", cells)
        except Exception as exc:
            _LOGGER.error("Failed to load solar calibration: %s", exc)

    def save(self) -> None:
        if not self._path:
            return
        try:
            with open(self._path, "w") as f:
                json.dump({"factors": self._factors, "today": self._today}, f)
        except Exception as exc:
            _LOGGER.error("Failed to save solar calibration: %s", exc)

    def factor(self, hour: int, month: int) -> float:
        return self._factors.get(self._key(hour, month), 1.0)

    def observe(self, now: datetime, actual_w, forecast_w) -> None:
        """Feed one measurement; measurements are rolled up per clock hour."""
        if actual_w is None:
            return
        hour = now.hour
        month = now.month
        date = now.date().isoformat()
        cur_slot = (self._cur["hour"], self._cur["month"])
        if self._cur["hour"] is None:
            self._cur = {"hour": hour, "month": month, "date": date, "sum": 0.0, "n": 0, "fc": forecast_w or 0.0}
        elif cur_slot != (hour, month):
            self._finalize()
            self._cur = {"hour": hour, "month": month, "date": date, "sum": 0.0, "n": 0, "fc": forecast_w or 0.0}
        self._cur["sum"] += max(0.0, actual_w)
        self._cur["n"] += 1
        if forecast_w:
            self._cur["fc"] = forecast_w

    def _finalize(self) -> None:
        c = self._cur
        if c["n"] <= 0 or c["fc"] < CALIB_MIN_FC_W:
            return
        avg = c["sum"] / c["n"]
        cell = self._key(c["hour"], c["month"])
        is_new = cell not in self._factors
        old = self._factors.get(cell, 1.0)
        # Always feed the intra-day weather residual (any weather).
        self._accumulate_today(c.get("date"), avg, c["fc"] * old)
        ratio = max(CALIB_MIN_RATIO, min(CALIB_MAX_RATIO, avg / c["fc"]))
        # Bootstrap: a cell that has never been learned starts from the observed
        # ratio on its first valid day, regardless of the weather. Without this a
        # house whose whole-day production sits below the clear-sky threshold
        # (heavy shading, soiling, bad orientation) would read as "cloudy" every
        # single day and stay stuck at 1.0 forever. Once the cell holds the
        # structural factor, the clear-sky residual normalises back to ~1 and the
        # gate below correctly rejects genuinely cloudy days.
        if is_new:
            self._factors[cell] = round(ratio, 4)
            return
        # Refine the long-term structural shading factor ONLY on clear-sky days.
        residual = self.today_residual(c.get("date"))
        if residual is not None and residual < CALIB_CLEAR_SKY_MIN:
            _LOGGER.debug(
                "Calib %s skipped (cloudy day, residual=%.2f)", cell, residual
            )
            return
        self._factors[cell] = round((1 - self._alpha) * old + self._alpha * ratio, 4)

    def _accumulate_today(self, date_str, actual_w: float, expected_w: float) -> None:
        if not date_str or expected_w <= 0:
            return
        if self._today.get("date") != date_str:
            self._today = {"date": date_str, "act": 0.0, "exp": 0.0}
        self._today["act"] += max(0.0, actual_w)
        self._today["exp"] += expected_w

    def today_residual(self, date_str) -> float | None:
        """Weather factor for `date_str` (≈1 clear, <1 cloudy, >1 unusually sunny).
        Returns None until enough daylight hours have elapsed."""
        t = self._today
        if not date_str or t.get("date") != date_str or t["exp"] < TODAY_MIN_EXP_WH:
            return None
        return max(TODAY_MIN_RATIO, min(TODAY_MAX_RATIO, t["act"] / t["exp"]))

    def apply(self, forecast_dict: dict, now: datetime | None = None) -> dict:
        """Return a calibrated copy of {hour_key: watts}.

        Long-term (hour × month) shading factors + intra-day weather residual.
        The residual is applied only to remaining hours of today so a cloudy
        morning immediately reshapes the rest of today's curve.
        """
        today_str = now.date().isoformat() if now else None
        residual = self.today_residual(today_str) if today_str else None
        out = {}
        for key, w in forecast_dict.items():
            try:
                hour = int(key[11:13])
                # Parse month from the date part of the key (YYYY-MM-DDTHH:mm)
                month = int(key[5:7])
            except (ValueError, IndexError):
                out[key] = round(w, 1)
                continue
            f = self.factor(hour, month)
            val = w * f
            if (residual is not None and now is not None
                    and key[:10] == today_str and hour >= now.hour):
                val *= residual
            out[key] = round(val, 1)
        return out

    @property
    def today_factor(self) -> float | None:
        return self.today_residual(datetime.now().date().isoformat())

    @property
    def cells_learned(self) -> int:
        """Number of (hour, month) cells that have been updated at least once."""
        return len(self._factors)

    @property
    def hours_learned(self) -> int:
        """Distinct hours that have at least one month cell learned."""
        return len({self._parse_key(k)[0] for k in self._factors if self._parse_key(k)})

    @property
    def mean_factor(self) -> float:
        if not self._factors:
            return 1.0
        return round(sum(self._factors.values()) / len(self._factors), 3)
