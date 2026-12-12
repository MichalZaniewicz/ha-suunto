"""Data update coordinator for the Suunto App (unofficial) integration."""

from __future__ import annotations

import asyncio
import logging
import math
from collections import defaultdict
from collections.abc import Iterator
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, CoreState, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import metrics, patterns
from .brief import daily_brief
from .health import STREAMS, StreamHealth
from . import statistics as suunto_stats
from .api import SportsTrackerClient, SuuntoAppAuthError, SuuntoAppError
from .const import (
    CONF_SPORT_COLORS,
    SPORT_PALETTE_SIZE,
    ACTIVITY_LOOKBACK_DAYS,
    CO2_KG_PER_LITRE,
    COMMUTE_TAG,
    CONF_FUEL_CONSUMPTION,
    CONF_FUEL_PRICE,
    CONF_GEAR,
    DEFAULT_FUEL_CONSUMPTION,
    DEFAULT_FUEL_PRICE,
    CURRENT_HR_MAX_GAP_MINUTES,
    DEEP_SCAN_REFRESH_DAYS,
    DOMAIN,
    PROFILE_REFRESH_HOURS,
    EVENT_NEW_RECORD,
    EVENT_NEW_WORKOUT,
    EVENT_WOKE_UP,
    FORECAST_DAYS,
    FOOT_ACTIVITY_IDS,
    JOULES_PER_KCAL,
    MAX_ROUTE_POINTS,
    AWAKE_MIN_STEPS,
    EARLIEST_WAKE_HOUR,
    NEW_WORKOUT_MAX_AGE_DAYS,
    NIGHT_PAUSE_DAILY_GAP_MINUTES,
    NIGHT_PAUSE_FAST_GAP_MINUTES,
    NIGHT_PAUSE_START_HOUR,
    RECENT_WORKOUTS_LIMIT,
    RECOVERY_LOOKBACK_DAYS,
    RECOVERY_TIME_CAP_S,
    SLEEP_LOOKBACK_DAYS,
    STANDARD_DISTANCES_M,
    STATS_LOOKBACK_DAYS,
    STATS_REFRESH_HOURS,
    STRESS_SAMPLE_MINUTES,
    STRESS_STATES,
    SYNC_STALE_HOURS,
    FITNESS_LOOKBACK_DAYS,
    WORKOUT_CACHE_GRACE_HOURS,
    WORKOUTS_FULL_REFRESH_HOURS,
    WORKOUTS_LOOKBACK_DAYS,
    WORKOUTS_RECENT_DAYS,
    activity_name,
)

_LOGGER = logging.getLogger(__name__)


def _hz_to_bpm(value: Any) -> int | None:
    """Convert a heart rate in Hz (beats/second) to integer bpm."""
    num = _as_float(value)
    if num is None or num <= 0:
        return None
    return round(num * 60)


def _frac_to_pct(value: Any) -> float | None:
    """Convert a 0..1 fraction to a 0..100 percentage."""
    num = _as_float(value)
    if num is None or num <= 0:
        return None
    return round(num * 100, 1)


def _sec_to_hours(value: Any) -> float | None:
    num = _as_float(value)
    return round(num / 3600, 2) if num else None


def _sec_to_min(value: Any) -> int | None:
    num = _as_float(value)
    return round(num / 60) if num else None


def _as_float(value: Any) -> float | None:
    """Coerce an API value to float, or None if it is not usable as a number.

    Non-finite values are rejected: Python's ``json.loads`` accepts the
    non-standard ``NaN`` / ``Infinity`` literals by default, and those survive
    ``float()`` only to blow up later in ``round()`` (``ValueError`` for NaN,
    ``OverflowError`` for infinity), which would fail the whole coordinator
    update. Screening here covers every numeric field at once.
    """
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _as_int(value: Any) -> int | None:
    num = _as_float(value)
    return round(num) if num is not None else None


def _parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    return dt_util.parse_datetime(str(value))


def _latest(records: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the record with the newest parseable timestamp."""
    best: dict[str, Any] | None = None
    best_ts: datetime | None = None
    for rec in records:
        ts = _parse_ts(rec.get("timestamp"))
        if ts is None:
            continue
        if best_ts is None or ts > best_ts:
            best, best_ts = rec, ts
    return best


def _sum_present(items: list[float | None]) -> float | None:
    """Sum values, returning None when none are present (vs 0 for a real zero)."""
    present = [v for v in items if v is not None]
    return sum(present) if present else None


def _weighted_avg(pairs: list[tuple[float | None, float]]) -> float | None:
    """Duration-weighted average of (value, weight), ignoring missing/zero values."""
    num = den = 0.0
    for value, weight in pairs:
        if value is None or value <= 0 or weight <= 0:
            continue
        num += value * weight
        den += weight
    return num / den if den else None


def _dedupe_sleep_snapshots(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep one record per sleep fragment, dropping repeated snapshots of it.

    Some watches make the export return the same fragment many times (same
    ``sleepId`` and start ``timestamp``), one growing snapshot per watch sync;
    summed, they turned an 8 h night into 129 h. The longest snapshot is the
    final one. Fragments of one night start at different times, so they stay
    separate; a record without a ``sleepId`` is kept as is.
    """
    best: dict[tuple[Any, Any], dict[str, Any]] = {}
    out: list[dict[str, Any]] = []
    for rec in records:
        sleep_id = (rec.get("entryData") or {}).get("sleepId")
        if sleep_id is None:
            out.append(rec)
            continue
        key = (sleep_id, rec.get("timestamp"))
        cur = best.get(key)
        if cur is None or (
            _as_float((rec.get("entryData") or {}).get("duration")) or 0.0
        ) > (_as_float((cur.get("entryData") or {}).get("duration")) or 0.0):
            best[key] = rec
    return out + list(best.values())


def _group_sleep_nights(
    records: list[dict[str, Any]],
) -> dict[Any, list[tuple[datetime, dict[str, Any]]]]:
    """Group sleep segments into nights via a noon-to-noon key.

    Suunto returns a night in fragments (one per wake interruption); a noon-to-
    noon key makes an evening start and its post-midnight continuation land in
    the same night, so they can be summed (the app shows the sum).
    """
    records = _dedupe_sleep_snapshots(records)
    segments = [r for r in records if not (r.get("entryData") or {}).get("isNap")]
    segments = segments or records
    groups: dict[Any, list[tuple[datetime, dict[str, Any]]]] = {}
    for rec in segments:
        ts = _parse_ts(rec.get("timestamp"))
        if ts is None:
            continue
        night_key = (dt_util.as_local(ts) - timedelta(hours=12)).date()
        groups.setdefault(night_key, []).append((ts, rec.get("entryData") or {}))
    return groups


def _aggregate_night(
    night: list[tuple[datetime, dict[str, Any]]],
) -> dict[str, Any]:
    """Sum/duration-weight one night's segments into a single summary."""
    night = sorted(night, key=lambda x: x[0])
    eds = [ed for _, ed in night]
    weights = [(_as_float(ed.get("duration")) or 0.0) for ed in eds]
    total_duration = _sum_present([_as_float(ed.get("duration")) for ed in eds])
    return {
        "timestamp": night[0][0],
        # Wake-up = end of the last sleep fragment. The API has no explicit wake
        # field, so we derive it as fragment start + its sleep duration (exact
        # bar any awake time inside a single fragment, usually a few minutes).
        "wake_time": max(
            (
                ts + timedelta(seconds=dur)
                for ts, ed in night
                if (dur := _as_float(ed.get("duration"))) and dur > 0
            ),
            default=None,
        ),
        "duration_hours": _sec_to_hours(total_duration),
        "duration_minutes": _sec_to_min(total_duration),
        "deep_minutes": _min_from_sum(eds, "deepSleepDuration"),
        "light_minutes": _min_from_sum(eds, "lightSleepDuration"),
        "rem_minutes": _min_from_sum(eds, "remSleepDuration"),
        "avg_hr_bpm": _hz_to_bpm(
            _weighted_avg([(_as_float(ed.get("hrAvg")), w) for ed, w in zip(eds, weights)])
        ),
        "min_hr_bpm": _hz_to_bpm(
            min(
                (v for ed in eds if (v := _as_float(ed.get("hrMin"))) and v > 0),
                default=None,
            )
        ),
        "quality_pct": _frac_to_pct(
            _weighted_avg([(_as_float(ed.get("quality")), w) for ed, w in zip(eds, weights)])
        ),
        "spo2_pct": _frac_to_pct(
            max((_as_float(ed.get("maxSpo2")) or 0 for ed in eds), default=0)
        ),
        "avg_hrv_ms": _round_avg(
            _weighted_avg([(_as_float(ed.get("avgHrv")), w) for ed, w in zip(eds, weights)])
        ),
        "segments": len(night),
    }


def _normalize_sleep(records: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the latest night's aggregated sleep summary."""
    groups = _group_sleep_nights(records)
    if not groups:
        return None
    key = max(groups)
    agg = _aggregate_night(groups[key])
    agg["night"] = key
    return agg


def _sleep_is_current(night: Any, now: datetime) -> bool:
    """Whether a night (noon-to-noon key) still counts as "last night".

    Example: the Saturday-to-Sunday night (key Saturday) stays current until
    Monday noon. The grace period covers a late-morning sync of the Sunday-to-
    Monday night, so readiness does not flicker every morning. If that newer
    night has still not arrived by Monday noon (watch not worn, wrong watch
    clock, not synced), Saturday's night must not be passed off as last night.
    """
    current_key = (dt_util.as_local(now) - timedelta(hours=12)).date()
    return night >= current_key - timedelta(days=1)


def is_last_night(night: Any, now: datetime) -> bool:
    """Whether a night (noon-to-noon key) is really last night, or newer.

    Stricter than _sleep_is_current, whose grace period until noon exists so
    readiness does not flicker on a late-morning sync. Everything that tells
    the athlete about "last night" (the sleep sensors' ``stale`` attribute,
    the daily brief, the AI insight, Assist, the last-night-sleep condition)
    uses this one instead, so the night before last is never passed off as
    last night while the watch has not synced. The day turns over at
    EARLIEST_WAKE_HOUR, not at midnight: at 00:30 tonight's sleep has barely
    begun, and the night before is still the one to talk about.

    """
    return is_night_before(night, (dt_util.as_local(now) - timedelta(hours=EARLIEST_WAKE_HOUR)).date())


def is_night_before(night: Any, day: date) -> bool:
    """Whether ``night`` is the night before ``day`` (key ``day - 1``), or newer.

    is_last_night for a fixed day: the AI insight judges the night against the
    day its analysis is for. ``night`` is a date in the coordinator data and
    an ISO string in stored results; ISO dates compare correctly as strings.
    """
    if night is None:
        return False
    return str(night) >= (day - timedelta(days=1)).isoformat()


def _night_finished(night: Any, wake_time: datetime | None) -> bool:
    """Whether a night's sleep has ended, not just a mid-night fragment of it.

    The watch also syncs while the athlete sleeps, so a night can first arrive
    as a 1-2 h fragment ending at 1-2 a.m. Its last fragment must end at or
    after EARLIEST_WAKE_HOUR on the morning after the night key; a genuine
    wake-up before that is left to the AI insight's fallback hour.
    """
    if night is None or wake_time is None:
        return False
    morning = datetime.combine(
        night + timedelta(days=1), time(EARLIEST_WAKE_HOUR), tzinfo=dt_util.DEFAULT_TIME_ZONE
    )
    return dt_util.as_local(wake_time) >= morning


def _steps_since(records: list[dict[str, Any]], since: datetime) -> float:
    """Sum the 24/7 activity steps recorded after ``since``."""
    total = 0.0
    for rec in records:
        ts = _parse_ts(rec.get("timestamp"))
        if ts is None or ts <= since:
            continue
        total += _as_float((rec.get("entryData") or {}).get("stepCount")) or 0.0
    return total


def _group_naps(
    records: list[dict[str, Any]],
) -> dict[Any, list[tuple[datetime, dict[str, Any]]]]:
    """Group nap segments (``isNap: true``) by plain local calendar date.

    Night sleep uses a noon-to-noon key so an evening start and its post-
    midnight continuation land together. A nap is taken mid-day, so it must
    use the calendar date it actually happened on - a noon-to-noon key would
    instead pull an afternoon nap into the bucket for the NEXT night (the one
    that starts that same evening), attributing it to the wrong day.
    """
    groups: dict[Any, list[tuple[datetime, dict[str, Any]]]] = {}
    for rec in _dedupe_sleep_snapshots(records):
        if not (rec.get("entryData") or {}).get("isNap"):
            continue
        ts = _parse_ts(rec.get("timestamp"))
        if ts is None:
            continue
        day_key = dt_util.as_local(ts).date()
        groups.setdefault(day_key, []).append((ts, rec.get("entryData") or {}))
    return groups


def _normalize_nap(records: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the most recent day's aggregated nap summary, or None if none."""
    groups = _group_naps(records)
    if not groups:
        return None
    key = max(groups)
    agg = _aggregate_night(groups[key])
    agg["date"] = key
    return agg


def _sleep_series(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Per-night HRV / resting-HR / duration series (oldest first) for baselines."""
    groups = _group_sleep_nights(records)
    series: list[dict[str, Any]] = []
    for key in sorted(groups):
        agg = _aggregate_night(groups[key])
        series.append(
            {
                "date": key,
                "hrv": agg["avg_hrv_ms"],
                "rhr": agg["min_hr_bpm"],
                "duration_h": agg["duration_hours"],
            }
        )
    return series


def _sleep_timings(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each night's sleep fragments as ``(start, end)`` minutes after noon of
    the night key (see patterns.py), for sleep regularity and bedtimes."""
    timings: list[dict[str, Any]] = []
    for key, night in sorted(_group_sleep_nights(records).items()):
        noon = datetime.combine(key, time(12), tzinfo=dt_util.DEFAULT_TIME_ZONE)
        intervals = [
            (start := (dt_util.as_local(ts) - noon).total_seconds() / 60, start + dur / 60)
            for ts, ed in night
            if (dur := _as_float(ed.get("duration"))) and dur > 0
        ]
        if intervals:
            timings.append({"night": key, "intervals": intervals})
    return timings


def _training_days(workouts: list[dict[str, Any]]) -> dict[date, dict[str, Any]]:
    """Local date -> {tss, late} for every day with a workout (normalized
    workouts). ``late`` = a workout on that day ended at or after
    patterns.LATE_WORKOUT_HOUR, or past midnight."""
    days: dict[date, dict[str, Any]] = {}
    for w in workouts:
        start = w.get("start_time")
        if not start:
            continue
        local_start = dt_util.as_local(start)
        stop = w.get("stop_time") or (
            start + timedelta(minutes=w["duration_minutes"])
            if w.get("duration_minutes")
            else start
        )
        local_stop = dt_util.as_local(stop)
        day = days.setdefault(local_start.date(), {"tss": 0.0, "late": False})
        day["tss"] += _as_float(w.get("tss")) or 0.0
        if (
            local_stop.date() > local_start.date()
            or local_stop.hour >= patterns.LATE_WORKOUT_HOUR
        ):
            day["late"] = True
    return days


def _min_from_sum(eds: list[dict[str, Any]], field: str) -> int | None:
    """Sum a per-segment seconds field across a night and convert to minutes."""
    total = _sum_present([_as_float(ed.get(field)) for ed in eds])
    return _sec_to_min(total)


def _round_avg(value: float | None) -> float | None:
    return round(value, 1) if value else None


def _normalize_recovery(records: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Pick the latest recovery record (fields: balance, stressState)."""
    record = _latest(records)
    if not record:
        return None
    ed = record.get("entryData") or {}
    return {
        "timestamp": _parse_ts(record.get("timestamp")),
        # Confirmed live fields: balance (0..1 fraction) and stressState (enum int).
        "balance_pct": _frac_to_pct(ed.get("balance")),
        "stress_state": _as_int(ed.get("stressState")),
        "stress_name": STRESS_STATES.get(_as_int(ed.get("stressState"))),
    }


def _stress_breakdown(records: list[dict[str, Any]], day: date) -> dict[str, Any] | None:
    """Minutes recovering / active / inactive / stressed on one local date.

    Each stressState sample covers STRESS_SAMPLE_MINUTES. The export can repeat
    a record (eventually consistent, like the workouts list), so samples are
    counted once per timestamp. None without a single sample that day.
    """
    by_ts: dict[datetime, str] = {}
    for rec in records:
        ts = _parse_ts(rec.get("timestamp"))
        if ts is None or dt_util.as_local(ts).date() != day:
            continue
        name = STRESS_STATES.get(_as_int((rec.get("entryData") or {}).get("stressState")))
        if name is not None:
            by_ts[ts] = name
    if not by_ts:
        return None
    minutes = {f"{name}_minutes": 0 for name in STRESS_STATES.values()}
    for name in by_ts.values():
        minutes[f"{name}_minutes"] += STRESS_SAMPLE_MINUTES
    return {"date": day.isoformat(), **minutes, "samples": len(by_ts)}


def _newest_data_time(
    sleep: list[dict[str, Any]],
    recovery: list[dict[str, Any]],
    activity: list[dict[str, Any]] | None,
    workouts: list[dict[str, Any]],
) -> datetime | None:
    """The newest moment any stream has data for, i.e. roughly the last sync.

    The watch uploads everything it recorded since the previous sync at once,
    so the newest record across the 24/7 streams (10-minute activity, 30-minute
    recovery, sleep fragment ends) and the workout stop times is where the data
    currently ends.
    """
    times: list[datetime] = []
    for rec in [*sleep, *recovery, *(activity or [])]:
        ts = _parse_ts(rec.get("timestamp"))
        if ts is None:
            continue
        duration = _as_float((rec.get("entryData") or {}).get("duration"))
        times.append(ts + timedelta(seconds=duration) if duration and duration > 0 else ts)
    for w in workouts:
        stop = _as_float(w.get("stopTime"))
        if stop:
            times.append(datetime.fromtimestamp(stop / 1000, tz=timezone.utc))
    return max(times, default=None)


def _sync_snapshot(last_sync: datetime | None, now: datetime) -> dict[str, Any] | None:
    """The last-sync sensor's state and attributes."""
    if last_sync is None:
        return None
    hours = max(0.0, (now - last_sync).total_seconds() / 3600)
    return {
        "last_sync": last_sync,
        "hours_ago": round(hours, 1),
        "stale": hours > SYNC_STALE_HOURS,
    }


def _day_activity(records: list[dict[str, Any]], day: Any) -> tuple[int | None, int | None]:
    """Total steps and active kcal over one local date, or (None, None) without data."""
    steps = 0.0
    energy = 0.0
    seen = False
    for rec in records:
        ts = _parse_ts(rec.get("timestamp"))
        if ts is None or dt_util.as_local(ts).date() != day:
            continue
        seen = True
        ed = rec.get("entryData") or {}
        # Confirmed live per-interval fields: stepCount + energyConsumption.
        steps += _as_float(ed.get("stepCount")) or 0.0
        energy += _as_float(ed.get("energyConsumption")) or 0.0
    if not seen:
        return None, None
    # energyConsumption is in joules (see JOULES_PER_KCAL) -> kcal.
    return _as_int(steps), _as_int(energy / JOULES_PER_KCAL)


def _normalize_activity(records: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Sum today's per-10-min steps/energy and take the most recent heart rate.

    Yesterday's totals ride along from the same fetch (the lookback covers two
    days): in the morning "today" is nearly empty, so the AI insight judges the
    daily goals on yesterday's complete day.
    """
    if not records:
        return None
    today = dt_util.now().date()
    steps, energy = _day_activity(records, today)
    yesterday_steps, yesterday_energy = _day_activity(records, today - timedelta(days=1))
    current_hr, hr_at = _current_hr(records)
    return {
        "date": today,
        "daily_steps": steps,
        "daily_energy_kcal": energy,
        "yesterday_steps": yesterday_steps,
        "yesterday_energy_kcal": yesterday_energy,
        "current_hr_bpm": current_hr,
        "current_hr_at": hr_at,
    }


def _profile_bmr(settings: dict[str, Any], today: Any) -> dict[str, Any] | None:
    """Basal metabolic rate (kcal/day) from the account profile, Mifflin-St Jeor.

    That formula reproduces the Suunto app's own BMR: verified live 2026-09-30,
    80 kg / 181 cm / 41 y / male -> 1731 here vs 1732 in the app. ``weight``
    arrives in GRAMS, ``height`` in cm, ``birthdate`` as epoch ms. Returns None
    when any input is missing, so a sparse profile never yields a made-up BMR.
    """
    weight_g = _as_float(settings.get("weight"))
    height_cm = _as_float(settings.get("height"))
    birth_ms = _as_float(settings.get("birthdate"))
    gender = str(settings.get("gender") or "").upper()
    if not weight_g or not height_cm or birth_ms is None or gender not in ("MALE", "FEMALE"):
        return None
    birth = datetime.fromtimestamp(birth_ms / 1000, tz=timezone.utc).date()
    age = today.year - birth.year - ((today.month, today.day) < (birth.month, birth.day))
    weight_kg = weight_g / 1000
    bmr = 10 * weight_kg + 6.25 * height_cm - 5 * age + (5 if gender == "MALE" else -161)
    if bmr <= 0:
        return None
    return {
        "bmr_kcal": round(bmr),
        "weight_kg": round(weight_kg, 1),
        "height_cm": round(height_cm),
        "age": age,
    }


def _profile_goals(settings: dict[str, Any]) -> dict[str, Any] | None:
    """The user's own targets from the Suunto app profile (``goals`` block).

    Confirmed live 2026-09-30: ``dailySteps`` (steps), ``dailyCalorieConsumption``
    (ACTIVE kcal, the same quantity as daily_energy), ``weeklyTrainingDuration``
    (seconds) and ``dailySleepGoal.duration`` (seconds). Each is optional;
    a missing or zero goal is left out rather than reported as 0.
    """
    goals = settings.get("goals")
    if not isinstance(goals, dict):
        return None
    sleep = goals.get("dailySleepGoal")
    training_s = _as_float(goals.get("weeklyTrainingDuration"))
    sleep_s = _as_float(sleep.get("duration")) if isinstance(sleep, dict) else None
    out = {
        "daily_steps": _as_int(goals.get("dailySteps")) or None,
        "daily_energy_kcal": _as_int(goals.get("dailyCalorieConsumption")) or None,
        "weekly_training_hours": round(training_s / 3600, 1) if training_s else None,
        "sleep_hours": round(sleep_s / 3600, 1) if sleep_s else None,
    }
    return out if any(value is not None for value in out.values()) else None


def _total_energy(active_kcal: int | None, bmr_kcal: int | None, now_local: datetime) -> int | None:
    """Today's total energy the way the Suunto app counts it.

    The app's "calories" figure is active energy plus BMR accrued so far today
    (checked live 2026-09-30: 689 active + 1732 x 0.89 of the day = 2228), so
    the BMR part grows through the day instead of landing all at midnight.
    """
    if active_kcal is None or bmr_kcal is None:
        return None
    midnight = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    fraction = min(max((now_local - midnight).total_seconds() / 86400, 0.0), 1.0)
    return round(active_kcal + bmr_kcal * fraction)


def _current_hr(records: list[dict[str, Any]]) -> tuple[int | None, datetime | None]:
    """Newest 24/7 heart rate, and when it was measured.

    The newest 10-min record often has no ``hr`` at all: during a workout the
    24/7 stream carries none (the workout records it instead), and a sync
    batch can end on an HR-less record. Taking the newest record blindly made
    the sensor flip to unknown every time. Instead take the newest record that
    HAS a heart rate, as long as it is within CURRENT_HR_MAX_GAP_MINUTES of the
    newest record overall - relative to the data, not to now, since the whole
    stream always lags by however long ago the watch last synced.
    """
    newest: datetime | None = None
    best: tuple[datetime, int] | None = None
    for rec in records:
        ts = _parse_ts(rec.get("timestamp"))
        if ts is None:
            continue
        if newest is None or ts > newest:
            newest = ts
        bpm = _hz_to_bpm((rec.get("entryData") or {}).get("hr"))
        if bpm is not None and (best is None or ts > best[0]):
            best = (ts, bpm)
    if best is None or newest is None:
        return None, None
    if newest - best[0] > timedelta(minutes=CURRENT_HR_MAX_GAP_MINUTES):
        return None, None
    return best[1], best[0]


def _sec_to_min_zero(value: Any) -> int | None:
    """Convert seconds to whole minutes, keeping a present zero as 0.

    Unlike :func:`_sec_to_min`, a real zero survives - a flat workout genuinely
    has 0 s of descent, and that should read "0 min", not "unknown". Only a
    missing field (an indoor session carries no altitude data at all) is None.
    """
    num = _as_float(value)
    return round(num / 60) if num is not None else None


def _dm_to_m(value: Any) -> int | None:
    """Convert an altitude in decimetres to whole metres.

    ``minAltitude`` / ``maxAltitude`` are DECIMETRES, unlike ``totalAscent`` and
    ``totalDescent``, which really are metres. Verified live against the
    per-point ``h`` altitude in ``workouts/{key}/data``: the ratio is 10.00 on
    every workout checked, from a 120 m city commute to a 2656 m alpine hike.
    Reading them as metres turned that hike into "26788 m".
    """
    num = _as_float(value)
    return round(num / 10) if num is not None else None


# OpenWeather-style 2-digit icon prefix -> human condition. WeatherExtension.
# weatherIcon carries a day/night suffix (e.g. "03d") that this ignores.
_WEATHER_CONDITIONS: dict[str, str] = {
    "01": "Clear sky",
    "02": "Few clouds",
    "03": "Scattered clouds",
    "04": "Broken clouds",
    "09": "Shower rain",
    "10": "Rain",
    "11": "Thunderstorm",
    "13": "Snow",
    "50": "Mist",
}


def _weather_condition(icon: Any) -> str | None:
    """Human label for an OpenWeather-style icon code, or None if unrecognised."""
    if not isinstance(icon, str) or len(icon) < 2:
        return None
    return _WEATHER_CONDITIONS.get(icon[:2])


def _extensions(workout: dict[str, Any], ext_type: str) -> Iterator[dict[str, Any]]:
    """Yield every typed ``extensions`` block of ``ext_type`` on ``workout``.

    A workout carries a list of typed blocks (``SummaryExtension``,
    ``FitnessExtension``, ``IntensityExtension``, ``WeatherExtension``) inside
    the same response the coordinator already fetches, so reading them costs no
    extra request. Malformed entries (a non-dict in the list, a missing list)
    are skipped rather than raising.
    """
    for ext in workout.get("extensions") or []:
        if isinstance(ext, dict) and ext.get("type") == ext_type:
            yield ext


def _extension(workout: dict[str, Any], ext_type: str) -> dict[str, Any]:
    """Return the first typed ``extensions`` block, or an empty dict.

    Use this when one block per workout is expected. When a caller needs to keep
    looking past an empty block, iterate :func:`_extensions` instead.
    """
    return next(_extensions(workout, ext_type), {})


def _centi_to_min(value: Any) -> float | None:
    """Convert centiseconds (timeInZone unit) to minutes.

    A present zero stays 0.0 (you spent 0 min in that HR zone) - only a truly
    absent value is None, so unused zones show "0 min" instead of "unknown".
    """
    num = _as_float(value)
    return round(num / 6000, 1) if num is not None else None


def _hr_zone_limits(workout: dict[str, Any]) -> dict[int, dict[str, int | None]]:
    """Heart-rate zone bounds in bpm, from ``IntensityExtension``.

    The workout carries the zone DURATIONS at top level (``timeInZone0..5``) but
    the thresholds live only here, as ``zones.heartRate.zone1..5.lowerLimit``.
    Without them "42 min in zone 3" says nothing about the effort that was.

    Each zone's upper bound is the next zone's lower bound; zone 5 is open-ended
    upwards, so it falls back to the user's max HR when the record has one. A
    bound that would not be above its own lower limit is dropped rather than
    emitted as a nonsense range.

    Zone 1 has no lower limit of its own in the live payload (confirmed on the
    test account: zones 2..5 came back as 131/140/149/158 with `userMaxHR` 182,
    while zone 1 was absent) - it is simply "everything below zone 2". So a zone
    is emitted when EITHER bound is known, and the unknown side is left out
    rather than invented; zone 1 then reads as an upper bound alone.

    Zone 0 (``timeInZone0``, "below zone 1" - time spent so easy it doesn't
    even reach zone 1) is synthesized the same way: its upper bound is zone
    1's own ``lowerLimit`` - a DIFFERENT value from zone 1's own reported
    upper bound (zone 2's lower). In the common case zone 1 carries no
    ``lowerLimit`` of its own (see above), so most of the time zone 0 gets no
    bpm attributes at all - reusing zone 1's upper (zone 2's lower) here
    would silently claim zone 0 and zone 1 share the exact same range, which
    is wrong on its face (they are separately tracked durations) and exactly
    the kind of invented bound this function otherwise refuses to emit.
    """
    lowers: dict[int, int] = {}
    for ext in _extensions(workout, "IntensityExtension"):
        heart_rate = ((ext.get("zones") or {}).get("heartRate")) or {}
        for number in range(1, 6):
            zone = heart_rate.get(f"zone{number}")
            if not isinstance(zone, dict):
                continue
            lower = _as_float(zone.get("lowerLimit"))
            if lower:  # a 0 lower limit is the "unset" sentinel, not a threshold
                lowers[number] = round(lower)
        if lowers:
            break  # an all-empty block must not stop the scan; a filled one does
    if not lowers:
        return {}
    user_max = _as_float((workout.get("hrdata") or {}).get("userMaxHR"))
    top = round(user_max) if user_max else None
    limits: dict[int, dict[str, int | None]] = {}
    for number in range(1, 6):
        lower = lowers.get(number)
        upper = lowers.get(number + 1) or (top if number == 5 else None)
        if upper is not None and lower is not None and upper <= lower:
            upper = None
        if lower is None and upper is None:
            continue
        limits[number] = {"lower_bpm": lower, "upper_bpm": upper}
    if 1 in lowers:
        limits[0] = {"lower_bpm": None, "upper_bpm": lowers[1]}
    return limits


def _normalize_laps(eventlaps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Per-lap splits from ``workouts/{key}/data``'s ``eventlaps``.

    Each row is the CUMULATIVE state at that lap's end (``{t, la, ln, s, h, v,
    d}``), so every value here is a delta against the previous lap (or the
    workout start, for lap 1). ``t`` is seconds from workout start - confirmed
    by this same endpoint's ``heartrates.t`` field, which uses that exact
    convention (see :meth:`SuuntoAppApiClient.async_get_workout_data`).

    ``s`` is assumed to be cumulative distance in METERS, matching every other
    distance field in this API - inferred from the field name and the
    surrounding schema, NOT independently confirmed against a live account
    this session. Treat as best-effort until checked, same caution this file
    already applies to ``SummaryExtension``'s suspect temperature fields.
    """
    laps: list[dict[str, Any]] = []
    prev_t = 0.0
    prev_s = 0.0
    for index, row in enumerate(eventlaps, start=1):
        t = _as_float(row.get("t"))
        if t is None or t < prev_t:
            continue  # malformed/out-of-order row - skip rather than emit a negative split
        s = _as_float(row.get("s"))
        duration_min = round((t - prev_t) / 60, 2)
        distance_km = round((s - prev_s) / 1000, 2) if s is not None and s >= prev_s else None
        pace_min_km = round(duration_min / distance_km, 2) if distance_km else None
        laps.append(
            {
                "lap": index,
                "duration_minutes": duration_min,
                "distance_km": distance_km,
                "pace_min_km": pace_min_km,
            }
        )
        prev_t = t
        if s is not None:
            prev_s = s
    return laps


def _first_polyline_point(polyline: Any) -> tuple[float, float] | None:
    """Decode the first ``(lat, lon)`` vertex of a Google-encoded polyline.

    Sports Tracker returns the workout GPS track as a precision-5 encoded
    polyline (field ``polyline``); its first vertex is the workout start. Only
    the first point is decoded - enough to drop a start marker on a map without
    carrying the whole track. Returns None for a workout with no GPS track
    (e.g. an indoor session) or an undecodable string.
    """
    if not isinstance(polyline, str) or not polyline:
        return None
    index = 0
    coords: list[float] = []
    try:
        for _ in range(2):  # first latitude, then longitude
            result = 0
            shift = 0
            while True:
                byte = ord(polyline[index]) - 63
                index += 1
                result |= (byte & 0x1F) << shift
                shift += 5
                if byte < 0x20:
                    break
            # The first vertex is stored as a delta from the (0, 0) origin, so
            # the decoded delta IS the coordinate.
            coords.append((~(result >> 1) if result & 1 else (result >> 1)) / 1e5)
    except (IndexError, TypeError):
        return None
    lat, lon = coords[0], coords[1]
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None  # garbled decode - don't emit a nonsense position
    if abs(lat) < 1e-4 and abs(lon) < 1e-4:
        return None  # "null island" (0, 0) - GPS no-fix sentinel, not a start
    return lat, lon


def _normalize_route(locations: list[dict[str, Any]]) -> list[list[float]]:
    """Build ``[[lat, lon, speed_kmh], ...]`` from a workout's dense GPS track.

    Source is ``workouts/{key}/data``'s ``locations`` rows (``{t, la, ln, s,
    h, v, d}`` - see CLAUDE.md's "Data units" notes), the SAME response
    already fetched for HR samples and lap splits (see the fetch loop in
    ``_async_update_statistics``) - not the workout LIST response's encoded
    ``polyline`` that ``_first_polyline_point`` decodes for just the start
    marker. ``locations`` is the better source for a full route: each row
    already carries its own position AND speed (``v``, cm/s) together, so
    there is no separate track to reconcile against - one pass, zero extra
    API calls either way.

    A row that decodes to "null island" (0, 0) - the same GPS-no-fix
    sentinel ``_first_polyline_point`` already screens out for the start
    point - or outside the valid lat/lon range is dropped. A missing or
    zero speed becomes 0.0 (stationary), never null, so a card can use the
    third element directly without a None-check.
    """
    points: list[list[float]] = []
    for row in locations:
        lat, lon = _as_float(row.get("la")), _as_float(row.get("ln"))
        if lat is None or lon is None:
            continue
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            continue
        if abs(lat) < 1e-4 and abs(lon) < 1e-4:
            continue
        speed_cms = _as_float(row.get("v"))
        speed_kmh = round(speed_cms * 0.036, 1) if speed_cms and speed_cms > 0 else 0.0
        points.append([round(lat, 6), round(lon, 6), speed_kmh])
    return points


def _downsample_route(
    points: list[list[float]], limit: int = MAX_ROUTE_POINTS
) -> list[list[float]]:
    """Evenly thin a GPS track down to at most ``limit`` vertices.

    See ``MAX_ROUTE_POINTS`` (const.py) for why this matters even though the
    attribute is excluded from the recorder: it is still sent to every
    connected frontend on each state update. Keeps the first and last vertex
    (start/finish) and strides evenly through the rest.
    """
    if not points:
        return []
    if len(points) <= limit:
        return [list(p) for p in points]
    step = (len(points) - 1) / (limit - 1)
    return [list(points[round(i * step)]) for i in range(limit)]


def _best_efforts(locations: list[dict[str, Any]]) -> dict[str, float]:
    """Fastest continuous-effort time (seconds) for each of ``STANDARD_
    DISTANCES_M`` within a single workout, from the SAME ``locations`` rows
    ``_normalize_route`` reads position/speed from - here reading ``t``
    (elapsed seconds) and ``s`` (cumulative metres) instead, since a best
    effort needs the full-resolution distance/time series, not the
    downsampled/reprojected route points.

    Classic O(n) two-pointer "shortest window covering >= target distance":
    since cumulative distance only increases, as the right edge advances the
    left edge only ever needs to advance too, never back up. Only distances
    the workout is actually long enough to cover appear in the result - a
    short interval session naturally has no 10K entry.

    This is an approximation, not a precise split: GPS samples are sparse
    (roughly one every ~10s on this watch), so the window that first reaches
    a target distance typically overshoots it slightly, making the reported
    time a touch slower than a perfectly-measured split would be. Strava's
    own "best effort" feature has the exact same sampling-driven bias -
    treated as an accepted approximation, not a bug to chase with
    interpolation.
    """
    points: list[tuple[float, float]] = []
    for row in locations:
        t = _as_float(row.get("t"))
        s = _as_float(row.get("s"))
        if t is None or s is None:
            continue
        points.append((t, s))
    points.sort(key=lambda p: p[0])

    results: dict[str, float] = {}
    for label, target in STANDARD_DISTANCES_M.items():
        best: float | None = None
        left = 0
        for right in range(len(points)):
            while left <= right and points[right][1] - points[left][1] >= target:
                elapsed = points[right][0] - points[left][0]
                if best is None or elapsed < best:
                    best = elapsed
                left += 1
        if best is not None:
            results[label] = round(best, 1)
    return results


def _normalize_workout(workout: dict[str, Any]) -> dict[str, Any]:
    activity_id = _as_int(workout.get("activityId"))
    start = workout.get("startTime")
    start_dt = (
        datetime.fromtimestamp(int(start) / 1000, tz=timezone.utc) if start else None
    )
    stop = workout.get("stopTime")
    stop_dt = (
        datetime.fromtimestamp(int(stop) / 1000, tz=timezone.utc) if stop else None
    )
    hrdata = workout.get("hrdata") or {}
    cadence = workout.get("cadence") or {}
    tss = workout.get("tss") or {}
    avg_speed = _as_float(workout.get("avgSpeed"))  # m/s
    avg_hr = _as_float(hrdata.get("workoutAvgHR"))
    # Recorded without heart rate (strap off, optical HR disabled): Suunto sends
    # 0 bpm and empty zones, and falls back to MET for TSS.
    has_hr = bool(avg_hr and avg_hr > 0)
    # When Suunto considers you recovered = workout end + its recovery time (s).
    reported_recovery_s = _as_float(workout.get("recoveryTime"))
    recovery_s = _recovery_seconds(workout, has_hr)
    recovered_at = (
        stop_dt + timedelta(seconds=recovery_s) if stop_dt and recovery_s else None
    )
    user_max_hr = _as_float(hrdata.get("userMaxHR"))
    distance = _as_float(workout.get("totalDistance"))
    energy = _as_float(workout.get("energyConsumption"))
    total_time = _as_float(workout.get("totalTime"))
    ascent = _as_float(workout.get("totalAscent"))
    cad_avg = _as_float(cadence.get("avg"))
    start_point = _first_polyline_point(workout.get("polyline"))
    # Peak Training Effect and the climb/descend split live in SummaryExtension.
    summary = _extension(workout, "SummaryExtension")
    pte = _as_float(summary.get("pte"))
    epoc = _as_float(summary.get("peakEpoc"))
    # The user's own post-workout rating, 1..5. Only set when they actually rated
    # the session on the watch, so it is absent on most workouts.
    feeling = _as_int(summary.get("feeling"))
    # Suunto's own classification of the session (COMMUTE, IMPACT_STRENGTH, ...).
    tags = [tag for tag in (workout.get("suuntoTags") or []) if isinstance(tag, str)]
    # Watch model, from the same SummaryExtension block (populated on effectively
    # every workout - 491/491 in the 2026-07-19 live probe).
    gear = summary.get("gear") or {}
    gear_model = gear.get("displayName") or gear.get("name") or None
    gear_manufacturer = gear.get("manufacturer") or None
    # On-site weather at the workout, outdoor sessions only (WeatherExtension is
    # absent indoors). Temperature arrives in KELVIN, humidity already in %.
    weather = _extension(workout, "WeatherExtension")
    weather_temp_k = _as_float(weather.get("temperature"))
    weather_wind_ms = _as_float(weather.get("windSpeed"))
    weather_icon = weather.get("weatherIcon")
    # Route achievements ("Fastest time on this route", ...) and this workout's
    # rank on its route, if Suunto tracked one. The per-item shape of
    # `achievements` was never confirmed live (only the field name and an
    # aggregate count, 48 across the whole history) - passed through untouched
    # rather than guessed at, same as the raw `tags` list above.
    raw_achievements = workout.get("achievements")
    achievements = raw_achievements if isinstance(raw_achievements, list) else []
    route_ranking = _as_int((workout.get("rankings") or {}).get("totalTimeOnRouteRanking"))
    # Altitude range comes from the barometer/GPS, so an indoor session has none.
    # There it arrives as a 0/0 pair (confirmed live on all 98 GPS-less sessions)
    # - treat that as "no reading" rather than claiming it happened at sea level.
    # Test the RAW fields, not the converted ones: _dm_to_m rounds, so anything
    # inside +/-0.4 m of sea level would otherwise collapse to 0 and be mistaken
    # for the sentinel, silently discarding a real reading from a beach run or a
    # coastal ride.
    raw_min = workout.get("minAltitude")
    raw_max = workout.get("maxAltitude")
    if not _as_float(raw_min) and not _as_float(raw_max):
        min_altitude = max_altitude = None
    else:
        min_altitude = _dm_to_m(raw_min)
        max_altitude = _dm_to_m(raw_max)
    return {
        "key": workout.get("key"),
        "activity_id": activity_id,
        "activity": activity_name(activity_id),
        "start_time": start_dt,
        "stop_time": stop_dt,
        # Timestamp when Suunto's recovery countdown finishes for this workout.
        "recovered_at": recovered_at,
        # Start GPS position (from the encoded track) - for a map marker.
        "start_lat": round(start_point[0], 6) if start_point else None,
        "start_lon": round(start_point[1], 6) if start_point else None,
        "duration_minutes": _sec_to_min(workout.get("totalTime")),
        "distance_meters": _as_int(workout.get("totalDistance")),
        "energy_kcal": _as_int(energy),
        "ascent_meters": _as_int(workout.get("totalAscent")),
        "descent_meters": _as_int(workout.get("totalDescent")),
        # Time spent climbing / descending (SummaryExtension, seconds).
        "ascent_time_minutes": _sec_to_min_zero(summary.get("ascentTime")),
        "descent_time_minutes": _sec_to_min_zero(summary.get("descentTime")),
        "min_altitude_meters": min_altitude,
        "max_altitude_meters": max_altitude,
        # Peak Training Effect - Suunto's own 1..5 rating for the session.
        "pte": round(pte, 1) if pte is not None else None,
        # Peak EPOC (excess post-exercise oxygen consumption), ml/kg.
        "epoc": round(epoc, 1) if epoc is not None else None,
        "feeling": feeling if feeling and 1 <= feeling <= 5 else None,
        "tags": tags,
        # Watch model (for the device registry) - None on a workout that carries
        # no gear block (e.g. manually added).
        "gear_model": gear_model,
        "gear_manufacturer": gear_manufacturer,
        # On-site weather (outdoor workouts only).
        "weather_temp_c": (
            round(weather_temp_k - 273.15, 1) if weather_temp_k is not None else None
        ),
        "weather_humidity_pct": _as_int(weather.get("humidity")),
        "weather_wind_kmh": (
            round(weather_wind_ms * 3.6, 1) if weather_wind_ms is not None else None
        ),
        "weather_wind_deg": _as_int(weather.get("windDirection")),
        "weather_condition": _weather_condition(weather_icon),
        "weather_icon_code": weather_icon if isinstance(weather_icon, str) else None,
        # Route achievements - raw upstream list - and this workout's rank on its
        # route, if any.
        "achievements": achievements,
        "route_ranking": route_ranking,
        "step_count": _as_int(workout.get("stepCount")),
        "recovery_time_hours": (
            round(recovery_s / 3600, 1) if recovery_s is not None else None
        ),
        # Suunto's own top-level value, set only when it was replaced above.
        "reported_recovery_time_hours": (
            round(reported_recovery_s / 3600, 1)
            if reported_recovery_s is not None and recovery_s != reported_recovery_s
            else None
        ),
        "has_hr": has_hr,
        # Heart rate (already in bpm).
        "avg_hr_bpm": _as_int(hrdata.get("workoutAvgHR")),
        "max_hr_bpm": _as_int(hrdata.get("workoutMaxHR")),
        # Speed (m/s -> km/h) and pace (already decimal min/km).
        "avg_speed_kmh": round(avg_speed * 3.6, 1) if avg_speed else None,
        "avg_pace_min_km": _as_float(workout.get("avgPace")) or None,
        # Cadence: object {avg, max}; expose the average (rpm/spm).
        "cadence": _as_int(cadence.get("avg")),
        # Steps/min equivalent, foot-based activities only. Suunto's own
        # cadence.avg is cycles/min for EVERY sport (confirmed live, see the
        # CADENCE QUESTION note in CLAUDE.md) - a cycle is 2 steps when
        # running/walking, but stays one pedal revolution for cycling etc.
        # Deliberately NOT changing last_cadence's own unit/state: that would
        # rewrite how existing history reads. This rides as an attribute
        # instead, same gating as stride_length_m below.
        "cadence_spm": (
            _as_int(cad_avg * 2)
            if cad_avg and activity_id in FOOT_ACTIVITY_IDS
            else None
        ),
        # Training Stress Score.
        "tss": (
            round(_as_float(tss.get("trainingStressScore")), 1)
            if tss.get("trainingStressScore")
            else None
        ),
        # Alternative TSS calculated from MET instead of HR (see _tss_met).
        "tss_met": _tss_met(workout),
        # Whether the rider typed this workout in manually rather than syncing
        # it from the watch - lets automations exclude manual entries from
        # anything that assumes real sensor data (HR, GPS, cadence, ...).
        "is_manually_added": (
            bool(manually_added)
            if (manually_added := workout.get("isManuallyAdded")) is not None
            else None
        ),
        # Zone thresholds in bpm, so the times below have a scale (may be empty).
        "hr_zone_limits": _hr_zone_limits(workout),
        # Time in each HR zone (centiseconds -> minutes). Zone 0 is "below
        # zone 1" - time too easy to register in any real zone.
        "zone0_min": _centi_to_min(workout.get("timeInZone0")),
        "zone1_min": _centi_to_min(workout.get("timeInZone1")),
        "zone2_min": _centi_to_min(workout.get("timeInZone2")),
        "zone3_min": _centi_to_min(workout.get("timeInZone3")),
        "zone4_min": _centi_to_min(workout.get("timeInZone4")),
        "zone5_min": _centi_to_min(workout.get("timeInZone5")),
        # --- Derived ---
        "pct_hrmax": (
            round(avg_hr / user_max_hr * 100)
            if avg_hr and user_max_hr
            else None
        ),
        "cal_per_km": (
            round(energy / (distance / 1000)) if energy and distance else None
        ),
        "ascent_rate_m_h": (
            round(ascent / (total_time / 3600)) if ascent and total_time else None
        ),
        # Stride length (distance per cadence cycle) - only meaningful for
        # foot-based activities; for cycling etc. cadence is pedal RPM, not steps.
        "stride_length_m": (
            round(avg_speed / (cad_avg / 60), 2)
            if avg_speed and cad_avg and activity_id in FOOT_ACTIVITY_IDS
            else None
        ),
    }


def _fitness_snapshot(workouts: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Latest VO2max / fitness age from the workouts' ``FitnessExtension``.

    Suunto only computes these from running and walking: confirmed live, 9 of 483
    workouts carried them and every one was a Walk or a Run, while all 302 rides
    had them as ``null``. So this scans the whole fetched window newest-first for
    the most recent workout that actually has a reading, instead of reading the
    last workout (which on a cyclist's account would be ``null`` nearly always).

    ``measured_at`` rides along so a stale reading is visible rather than being
    mistaken for today's.
    """
    for workout in workouts:  # already sorted newest first
        # Iterate rather than take the first block: an all-null FitnessExtension
        # must not stop the scan, since a later block may carry the reading.
        for ext in _extensions(workout, "FitnessExtension"):
            vo2 = _as_float(ext.get("vo2Max"))
            estimated = _as_float(ext.get("estimatedVo2Max"))
            age = _as_int(ext.get("fitnessAge"))
            if vo2 is None and estimated is None and age is None:
                continue
            start = workout.get("startTime")
            return {
                "vo2max": round(vo2, 1) if vo2 is not None else None,
                "estimated_vo2max": (
                    round(estimated, 1) if estimated is not None else None
                ),
                "fitness_age": age,
                "measured_at": (
                    datetime.fromtimestamp(int(start) / 1000, tz=timezone.utc)
                    if start
                    else None
                ),
                "activity": activity_name(_as_int(workout.get("activityId"))),
            }
    return None


def _device_snapshot(workouts: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Newest workout's watch model (``gear_model``/``gear_manufacturer``).

    ``workouts`` must already be normalized (newest first). Present on
    effectively every workout (491/491 in the 2026-07-19 live probe), so this
    rarely needs to look past the first one - but scans anyway in case a
    manually-added or edited workout carries no gear block.
    """
    for w in workouts:
        model = w.get("gear_model")
        if model:
            return {"model": model, "manufacturer": w.get("gear_manufacturer") or "Suunto"}
    return None


def _longest_streak(workouts: list[dict[str, Any]]) -> int:
    """Longest run of consecutive LOCAL calendar days with >=1 workout.

    ``workouts`` is normalized (has ``start_time``); order doesn't matter, the
    dates are sorted here. A pure extremum, so it's valid to compute this over
    any window and later keep the max across windows (see ``_merge_records``).
    """
    dates = sorted(
        {dt_util.as_local(w["start_time"]).date() for w in workouts if w.get("start_time")}
    )
    if not dates:
        return 0
    best = current = 1
    for prev, nxt in zip(dates, dates[1:]):
        gap = (nxt - prev).days
        if gap == 1:
            current += 1
            best = max(best, current)
        elif gap > 1:
            current = 1
    return best


def _current_streak(workouts: list[dict[str, Any]], today: date) -> int:
    """Consecutive LOCAL calendar days with >=1 workout, counted backward from
    today (or from yesterday if today has no workout yet - a day not yet
    trained doesn't break the streak until it's fully elapsed).

    Unlike ``_longest_streak`` (a pure historical extremum, safe to merge with
    ``_merge_records``), this is a point-in-time state that must reset to 0
    the moment a day is skipped - so it is always recomputed fresh from the
    current window, never seeded or merged.
    """
    dates = {
        dt_util.as_local(w["start_time"]).date() for w in workouts if w.get("start_time")
    }
    cursor = today if today in dates else today - timedelta(days=1)
    streak = 0
    while cursor in dates:
        streak += 1
        cursor -= timedelta(days=1)
    return streak


def _recovery_seconds(workout: dict[str, Any], has_hr: bool) -> float | None:
    """Recovery time (s) for a workout, not trusting the 5-day cap without HR.

    The top-level ``recoveryTime`` is what we always used. On a workout with
    no heart rate it can sit at exactly RECOVERY_TIME_CAP_S (5 days) - the
    watch had no intensity signal, so that reads as a ceiling, not a verdict.
    There SummaryExtension.recoveryTime is used instead, if it has one.
    """
    reported = _as_float(workout.get("recoveryTime"))
    if has_hr or reported is None or reported < RECOVERY_TIME_CAP_S:
        return reported
    fallback = _as_float(_extension(workout, "SummaryExtension").get("recoveryTime"))
    return fallback if fallback and fallback > 0 else reported


def _tss_met(workout: dict[str, Any]) -> float | None:
    """MET-based Training Stress Score, an alternative to the HR-based ``tss``.

    ``tssList`` carries one entry per calculation method (CLAUDE.md notes a
    live example: HR 148.2 vs MET 189.9 on the same workout), but the exact
    per-item key names were never confirmed live - scans defensively for a
    MET-labeled entry instead of assuming a fixed shape, same precedent as the
    raw ``achievements`` passthrough below.
    """
    for item in workout.get("tssList") or []:
        if not isinstance(item, dict):
            continue
        method = str(
            item.get("type") or item.get("calculationMethod") or item.get("method") or ""
        ).upper()
        if method != "MET":
            continue
        for value_key in ("trainingStressScore", "value", "tss"):
            value = _as_float(item.get(value_key))
            if value is not None:
                return round(value, 1)
    return None


def _best_workout(
    workouts: list[dict[str, Any]],
    value_fn: Callable[[dict[str, Any]], Any],
    *,
    prefer_max: bool,
) -> dict[str, Any] | None:
    """Scan ``workouts`` for the one maximizing (or minimizing) ``value_fn``.

    Returns ``{value, key, start_time, activity}`` for the winner, or None if
    no workout in the list has a usable value (e.g. no foot-activity workout
    for a pace record).
    """
    best_workout: dict[str, Any] | None = None
    best_value: float | None = None
    for w in workouts:
        value = value_fn(w)
        if value is None:
            continue
        if best_value is None or (value > best_value if prefer_max else value < best_value):
            best_value = value
            best_workout = w
    if best_workout is None or best_value is None:
        return None
    return {
        "value": best_value,
        "key": best_workout.get("key"),
        "start_time": best_workout.get("start_time"),
        "activity": best_workout.get("activity"),
    }


def _better_pr(
    a: dict[str, Any] | None, b: dict[str, Any] | None, *, prefer_max: bool
) -> dict[str, Any] | None:
    """Pick whichever of two PR entries (see ``_best_workout``) is better."""
    if a is None:
        return b
    if b is None:
        return a
    if prefer_max:
        return a if a["value"] >= b["value"] else b
    return a if a["value"] <= b["value"] else b


def _records_snapshot(workouts: list[dict[str, Any]]) -> dict[str, Any]:
    """All-time-candidate personal records from a window of normalized workouts.

    Always returns a full dict (unlike ``_fitness_snapshot``'s Optional) - an
    empty window just yields Nones/0, which ``_merge_records`` treats as "no
    improvement" rather than "no data". Pace is restricted to foot activities
    (cycling's ``avg_pace_min_km`` isn't a meaningful "pace" record), same
    gating ``_normalize_workout`` already uses for stride length.
    """
    foot_workouts = [w for w in workouts if w.get("activity_id") in FOOT_ACTIVITY_IDS]
    return {
        "longest_streak_days": _longest_streak(workouts),
        "fastest_pace": _best_workout(
            foot_workouts, lambda w: w.get("avg_pace_min_km"), prefer_max=False
        ),
        "biggest_climb": _best_workout(
            workouts, lambda w: w.get("ascent_meters"), prefer_max=True
        ),
        "longest_workout": _best_workout(
            workouts, lambda w: w.get("duration_minutes"), prefer_max=True
        ),
        "farthest_workout": _best_workout(
            workouts, lambda w: w.get("distance_meters"), prefer_max=True
        ),
        "hardest_workout": _best_workout(
            workouts, lambda w: w.get("tss"), prefer_max=True
        ),
    }


def _merge_records(
    a: dict[str, Any] | None, b: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Combine two records snapshots, keeping the better value per field.

    Lets a one-off deep scan (which may reach further back than the normal
    fetch window) and this cycle's normal-window scan coexist: a genuinely
    new personal best set today is picked up, while an older record the deep
    scan found beyond the normal window is never lost to a smaller window's
    "improvement".
    """
    if a is None:
        return b
    if b is None:
        return a
    merged: dict[str, Any] = {
        "longest_streak_days": max(
            a.get("longest_streak_days") or 0, b.get("longest_streak_days") or 0
        )
    }
    for field, prefer_max in (
        ("fastest_pace", False),
        ("biggest_climb", True),
        ("longest_workout", True),
        ("farthest_workout", True),
        ("hardest_workout", True),
    ):
        merged[field] = _better_pr(a.get(field), b.get(field), prefer_max=prefer_max)
    return merged


# Record field -> (whether bigger is better, unit of its value) for
# _broken_records. Values are as _records_snapshot holds them.
_RECORD_FIELDS: dict[str, tuple[bool, str]] = {
    "farthest_workout": (True, "m"),
    "longest_workout": (True, "min"),
    "hardest_workout": (True, "TSS"),
    "biggest_climb": (True, "m"),
    "fastest_pace": (False, "min/km"),
}


def _iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


def _broken_records(
    records_before: dict[str, Any] | None,
    records_after: dict[str, Any] | None,
    efforts_before: dict[str, dict[str, Any]],
    efforts_after: dict[str, dict[str, Any]],
    recent: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """The personal records recent workouts just broke (pure).

    ``recent`` maps the key of every workout that started within
    NEW_WORKOUT_MAX_AGE_DAYS to its normalized workout. A record counts only
    when its new holder is one of them AND it beats a value that was already
    known: a fresh install, a first best effort over a distance or a first
    foot workout's pace announce nothing, and neither does a deep rescan that
    finds an older workout (not recent) or drops a deleted one (worse, not
    better). Once announced, the record is in ``*_before`` next cycle, so it
    is never announced twice. JSON-ready (the event may be held in the Store).
    """
    before = records_before or {}
    after = records_after or {}
    broken: list[dict[str, Any]] = []

    def _entry(kind: str, new: dict[str, Any], old_value: Any, unit: str) -> dict[str, Any]:
        workout = recent.get(new.get("key")) or {}
        return {
            "record": kind,
            "value": new["value"],
            "previous": old_value,
            "unit": unit,
            "key": new.get("key"),
            "activity": new.get("activity") or workout.get("activity"),
            "start_time": _iso(new.get("start_time") or workout.get("start_time")),
        }

    for field, (bigger_is_better, unit) in _RECORD_FIELDS.items():
        old, new = before.get(field), after.get(field)
        if not old or not new or new.get("key") not in recent:
            continue
        if (new["value"] > old["value"]) if bigger_is_better else (new["value"] < old["value"]):
            broken.append(_entry(field, new, old["value"], unit))

    # A streak has no holder workout: the newest recent workout extended it.
    old_streak, new_streak = before.get("longest_streak_days"), after.get("longest_streak_days")
    if old_streak and new_streak and new_streak > old_streak and recent:
        newest = max(
            recent.values(),
            key=lambda w: w.get("start_time") or datetime.min.replace(tzinfo=timezone.utc),
        )
        broken.append(
            _entry("longest_streak", {"value": new_streak, "key": newest.get("key")}, old_streak, "d")
        )

    for distance in STANDARD_DISTANCES_M:
        old, new = efforts_before.get(distance), efforts_after.get(distance)
        if not old or not new or new.get("key") not in recent:
            continue
        if new["value"] < old["value"]:
            broken.append({**_entry("best_effort", new, old["value"], "s"), "distance": distance})
    return broken


def _workouts_since(workouts: list[dict[str, Any]], since: date) -> list[dict[str, Any]]:
    """Normalized workouts whose LOCAL start date is on/after ``since``.

    Used for the calendar-month records snapshot: unlike the all-time records
    (``_async_deep_scan``), a month's worth of workouts is always well
    inside the normal 90-day fetch window, so no deep scan/seeding is needed -
    it is simply recomputed fresh from ``norm_workouts`` every cycle and
    naturally resets itself on the 1st of the month. Also used to bound the
    calendar-YEAR records/totals to since Jan 1 - that one DOES still need a
    deep scan (a year doesn't fit inside 90 days), this just filters
    whichever batch (normal window or deep scan) it's handed either way - see
    ``_async_deep_scan``.
    """
    return [
        w
        for w in workouts
        if w.get("start_time") and dt_util.as_local(w["start_time"]).date() >= since
    ]


def _period_totals_snapshot(workouts: list[dict[str, Any]]) -> dict[str, Any]:
    """Plain totals over a window of workouts - distance, time, energy,
    workout count, active days, and the single most-common activity. Used
    for both the calendar-month and calendar-year "in review" sensors; the
    only difference between them is which workouts the caller passes in.

    For the YEAR window specifically: deliberately NOT merged the way
    ``_merge_records`` merges two PR snapshots - a sum would double-count a
    workout present in both the deep scan and the current window. That
    caller de-duplicates by workout ``key`` first
    (``self._year_workouts_cache``) and passes the already-deduplicated
    list here. The MONTH window needs no such care - a month always fits
    inside the normal 90-day fetch window, so it is simply recomputed fresh
    from ``norm_workouts`` every cycle (see ``_workouts_since``), same as
    ``records_month`` already does.
    """
    total_distance = sum(w.get("distance_meters") or 0 for w in workouts)
    total_minutes = sum(w.get("duration_minutes") or 0 for w in workouts)
    total_energy = sum(w.get("energy_kcal") or 0 for w in workouts)
    active_days = len(
        {
            dt_util.as_local(w["start_time"]).date()
            for w in workouts
            if w.get("start_time")
        }
    )
    activity_counts: dict[str, int] = {}
    for w in workouts:
        if activity := w.get("activity"):
            activity_counts[activity] = activity_counts.get(activity, 0) + 1
    main_activity, main_count = (
        max(activity_counts.items(), key=lambda item: item[1])
        if activity_counts
        else (None, 0)
    )
    return {
        "workouts": len(workouts),
        "distance_km": round(total_distance / 1000, 1),
        "time_hours": round(total_minutes / 60, 1),
        "energy_kcal": total_energy,
        "active_days": active_days,
        "main_activity": main_activity,
        "main_activity_workouts": main_count,
        "main_activity_pct": (
            round(main_count / len(workouts) * 100, 1) if workouts else None
        ),
    }


def _commute_snapshot(
    workouts: list[dict[str, Any]], litres_per_100km: float, price_per_litre: float
) -> dict[str, Any]:
    """Commute totals over a window of normalized workouts, plus what the car
    left at home would have cost.

    A commute is whatever Suunto itself tagged COMMUTE (``suuntoTags``) - no
    guessing from routes or times of day here. Savings assume every commuted
    kilometre replaced a car kilometre at the configured consumption and fuel
    price; CO2 is tailpipe only.
    """
    commutes = [w for w in workouts if COMMUTE_TAG in (w.get("tags") or [])]
    distance_km = sum(w.get("distance_meters") or 0 for w in commutes) / 1000
    minutes = [w["duration_minutes"] for w in commutes if w.get("duration_minutes")]
    fuel_l = distance_km * litres_per_100km / 100
    return {
        "rides": len(commutes),
        "distance_km": round(distance_km, 1),
        "days": len(
            {
                dt_util.as_local(w["start_time"]).date()
                for w in commutes
                if w.get("start_time")
            }
        ),
        "avg_duration_min": round(sum(minutes) / len(minutes), 1) if minutes else None,
        "fuel_saved_l": round(fuel_l, 1),
        "money_saved": round(fuel_l * price_per_litre, 2),
        "co2_saved_kg": round(fuel_l * CO2_KG_PER_LITRE, 1),
        # The figures the savings above were computed with (integration options),
        # so a card can show them or recompute with its own.
        "fuel_l_per_100km": litres_per_100km,
        "fuel_price_per_litre": price_per_litre,
    }


def gear_after_service(
    gear: list[dict[str, Any]], gear_id: str, by_activity: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    """The gear list with ``gear_id`` reset to 0 km after a service or a
    replacement: counting starts again from that sport's lifetime distance
    now. Shared by Configure > Gear service and the Gear service to-do list
    (todo.py), so both do exactly the same."""
    lifetime = {a.get("activity_id"): a.get("distance_km") or 0.0 for a in by_activity or []}
    out = []
    for item in gear:
        item = dict(item)
        if item.get("id") == gear_id:
            item["start_km"] = 0
            item["baseline_km"] = lifetime.get(item.get("activity_id"), item.get("baseline_km", 0.0))
        out.append(item)
    return out


def _gear_snapshot(
    gear: list[dict[str, Any]], by_activity: list[dict[str, Any]] | None
) -> dict[str, dict[str, Any]]:
    """Distance on each user-defined piece of gear, keyed by its id.

    Gear km = what the user said it already had when they added it, plus the
    growth of that sport's LIFETIME distance since then (``baseline_km`` is
    the lifetime figure captured at that moment). Lifetime totals come with
    every cycle, so this needs no history scan and survives restarts. When
    the lifetime stats are missing this cycle, the distance is None rather
    than a guess.
    """
    lifetime = {
        a.get("activity_id"): a.get("distance_km") or 0.0 for a in by_activity or []
    }
    out: dict[str, dict[str, Any]] = {}
    for item in gear:
        gear_id = item.get("id")
        if not gear_id:
            continue
        now_km = lifetime.get(item.get("activity_id"), 0.0) if by_activity else None
        interval = _as_float(item.get("interval_km"))
        distance = (
            round(
                (_as_float(item.get("start_km")) or 0.0)
                + max(now_km - (_as_float(item.get("baseline_km")) or 0.0), 0.0),
                1,
            )
            if now_km is not None
            else None
        )
        out[gear_id] = {
            "name": item.get("name"),
            "activity": activity_name(item.get("activity_id")),
            "distance_km": distance,
            "interval_km": interval,
            "remaining_km": (
                round(interval - distance, 1)
                if interval and distance is not None
                else None
            ),
            "service_due": (
                distance >= interval if interval and distance is not None else None
            ),
        }
    return out


def _assign_sport_palette(palette: dict[str, int], sports: list[str]) -> dict[str, int]:
    """Give every sport not in ``palette`` a slot of the cards' sport palette.

    A sport keeps its slot for good (the Store remembers it), so its colour
    never changes when another sport overtakes it. New sports come in the
    order given (most workouts first) and take the lowest free slot; once all
    SPORT_PALETTE_SIZE are taken they share, cycling through them.
    """
    out = dict(palette)
    for sport in sports:
        if not sport or sport in out:
            continue
        used = set(out.values())
        free = [n for n in range(1, SPORT_PALETTE_SIZE + 1) if n not in used]
        out[sport] = free[0] if free else len(out) % SPORT_PALETTE_SIZE + 1
    return out


def _parse_sport_colors(text: str | None, sports: list[str]) -> tuple[dict[str, str], list[str]]:
    """The Sport colours option: one ``Name: colour`` a line.

    The name matches a known sport case-insensitively and the result is keyed
    by the sport's own spelling. A line without a colon, without a colour or
    naming no known sport is returned in the second list (shown in Repairs).
    The colour is passed on as written: the cards check it with CSS.supports.
    """
    known = {sport.casefold(): sport for sport in sports if sport}
    colors: dict[str, str] = {}
    unmatched: list[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        name, sep, color = line.partition(":")
        sport = known.get(name.strip().casefold())
        if not sep or not color.strip() or sport is None:
            unmatched.append(line)
            continue
        colors[sport] = color.strip()
    return colors, unmatched


def _lifetime_by_activity(stats: dict[str, Any]) -> list[dict[str, Any]]:
    """Per-activity lifetime totals from the stats payload's ``allStats`` list.

    Each entry uses different keys than the top-level totals (verified live):
    ``_id`` is the activityId, and the sums are ``totalDistance`` (m),
    ``totalTime`` (s), ``energyConsumption`` (kcal), ``numberOfWorkouts``.
    Sorted by workout count, most first.
    """
    out: list[dict[str, Any]] = []
    for item in stats.get("allStats") or []:
        if not isinstance(item, dict):
            continue
        count = _as_int(item.get("numberOfWorkouts"))
        if not count:  # skip empty / zero-workout activity buckets
            continue
        activity_id = _as_int(item.get("_id"))
        distance = _as_float(item.get("totalDistance"))
        time_s = _as_float(item.get("totalTime"))
        out.append(
            {
                "activity": activity_name(activity_id),
                "activity_id": activity_id,
                "workouts": count,
                "distance_km": round(distance / 1000, 1) if distance else None,
                "time_hours": round(time_s / 3600, 1) if time_s else None,
                "energy_kcal": _as_int(item.get("energyConsumption")),
            }
        )
    out.sort(key=lambda a: a["workouts"] or 0, reverse=True)
    return out


def _normalize_stats(stats: dict[str, Any]) -> dict[str, Any] | None:
    """Flatten the lifetime workout-stats payload."""
    if not stats:
        return None
    distance = _as_float(stats.get("totalDistanceSum"))
    time_s = _as_float(stats.get("totalTimeSum"))
    return {
        "distance_km": round(distance / 1000, 1) if distance else None,
        "time_hours": round(time_s / 3600, 1) if time_s else None,
        "energy_kcal": _as_int(stats.get("totalEnergyConsumptionSum")),
        "workouts": _as_int(stats.get("totalNumberOfWorkoutsSum")),
        "active_days": _as_int(stats.get("totalDays")),
        "by_activity": _lifetime_by_activity(stats),
    }


# The daily coordinator's history Store (see _async_load_store): seeds and
# go-forward results that would otherwise be lost or re-fetched on a restart.
STORE_VERSION = 1
# Delay before a changed Store is written, so one update cycle is one write.
STORE_SAVE_DELAY_S = 30
# Seconds after Home Assistant has started before the held events go out
# (see _async_started): older versions arm automation triggers only then.
HELD_EVENTS_DELAY_S = 5
# Datetime fields inside the stored snapshots. JSON keeps them as ISO strings,
# and the sensors call .isoformat() / as_local() on them, so they are turned
# back into datetimes on load.
_STORE_DATETIME_KEYS = frozenset({"start_time", "measured_at"})
# What the year totals, year records and year commutes read from a workout
# (_period_totals_snapshot, _records_snapshot, _commute_snapshot). The year
# cache keeps only these, which keeps the Store small.
_YEAR_FIELDS = (
    "key",
    "activity",
    "activity_id",
    "start_time",
    "distance_meters",
    "duration_minutes",
    "energy_kcal",
    "avg_pace_min_km",
    "ascent_meters",
    "tss",
    "tags",
)


def _year_entry(workout: dict[str, Any]) -> dict[str, Any]:
    """The part of a normalized workout the year cache keeps."""
    return {field: workout.get(field) for field in _YEAR_FIELDS}


def _encode_store(value: Any) -> Any:
    """Make a snapshot JSON-safe: datetimes become ISO strings."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _encode_store(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_encode_store(item) for item in value]
    return value


def _decode_store(value: Any) -> Any:
    """Undo _encode_store for the known datetime fields."""
    if isinstance(value, dict):
        return {
            key: (
                _parse_ts(item)
                if key in _STORE_DATETIME_KEYS and isinstance(item, str)
                else _decode_store(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_decode_store(item) for item in value]
    return value


def _night_pause(
    now_local: datetime, last_local: datetime | None, gap_minutes: int
) -> bool:
    """True when this poll can be skipped for the night pause.

    Only between NIGHT_PAUSE_START_HOUR and EARLIEST_WAKE_HOUR (local), only
    when the last fetch was on the same local date (so the first poll after
    midnight always fetches: the daily totals start over), and only while the
    last fetch is less than ``gap_minutes`` old. Both times are local.
    """
    if last_local is None:
        return False
    hour = now_local.hour
    if EARLIEST_WAKE_HOUR <= hour < NIGHT_PAUSE_START_HOUR:
        return False
    if now_local.date() != last_local.date():
        return False
    return now_local - last_local < timedelta(minutes=gap_minutes)


def _workouts_full_due(
    now: datetime, full_at: datetime | None, cache_empty: bool, force: bool
) -> bool:
    """Whether this cycle fetches the whole workouts window, not just the
    newest WORKOUTS_RECENT_DAYS: on a forced sync, while the cache is empty
    (first cycle after a start), and every WORKOUTS_FULL_REFRESH_HOURS."""
    return (
        force
        or cache_empty
        or full_at is None
        or now - full_at >= timedelta(hours=WORKOUTS_FULL_REFRESH_HOURS)
    )


def _stats_due(
    now: datetime,
    fetched_at: datetime | None,
    have_stats: bool,
    new_keys: bool,
    recheck: bool,
    force: bool,
) -> bool:
    """Whether the lifetime totals are fetched this cycle: when none are held,
    when a new workout arrived (and once more the cycle after, as the totals
    can lag behind the list), on a forced sync, and every STATS_REFRESH_HOURS."""
    return (
        force
        or not have_stats
        or new_keys
        or recheck
        or fetched_at is None
        or now - fetched_at >= timedelta(hours=STATS_REFRESH_HOURS)
    )


def _since_ms(now: datetime, days: int) -> int:
    """Epoch-milliseconds cutoff ``days`` before ``now``."""
    return int((now - timedelta(days=days)).timestamp() * 1000)


def _since_hour_ms(now: datetime, days: int) -> int:
    """Like _since_ms, but rounded down to the start of that UTC hour.

    For streams that feed the hourly statistics. A cutoff in the middle of an
    hour (say 03:27) makes the oldest hourly bucket hold only part of its
    samples, and the re-import then overwrote that hour's full total with the
    smaller one every cycle - the steps/energy running sums sank a little each
    hour (seen live: -98 steps overnight), and the oldest HR/balance/stress
    mean lost samples. Starting on the hour keeps every bucket complete.
    """
    cutoff = suunto_stats.floor_hour(now - timedelta(days=days))
    return int(cutoff.timestamp() * 1000)


class SuuntoActivityCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Fast coordinator: live-ish activity (current HR, daily steps/energy)."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: SportsTrackerClient,
        scan_interval: timedelta,
    ) -> None:
        """Initialize the live coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name="Suunto live",
            update_interval=scan_interval,
            config_entry=entry,
        )
        self._client = client
        # Highest steps/energy seen so far today, keyed by the local date they
        # belong to. See _apply_daily_floor.
        self._day_peak: dict[str, Any] = {}
        # BMR from the account profile (see _profile_bmr) and when it was
        # last fetched; refreshed every PROFILE_REFRESH_HOURS.
        self._profile: dict[str, Any] | None = None
        self._profile_fetched_at: datetime | None = None
        # Targets set in the Suunto app (see _profile_goals), from the same fetch.
        self._goals: dict[str, Any] | None = None
        # Last successful activity fetch, for the night pause (_night_pause),
        # and a one-shot flag that skips the pause (the Sync now button).
        self._fetched_at: datetime | None = None
        self.force_next = False
        # Per-stream success/failure record (health.py); __init__.py hands both
        # coordinators of an entry the same instance.
        self.health = StreamHealth()

    async def _async_refresh_profile(self) -> None:
        """Fetch the profile for BMR at most once per PROFILE_REFRESH_HOURS.

        Non-fatal: a failed fetch keeps the previous BMR (or none), so the
        activity sensors never go unavailable because of it. A real auth
        failure still surfaces for the reauth flow.
        """
        now = dt_util.utcnow()
        if self._profile_fetched_at and now - self._profile_fetched_at < timedelta(
            hours=PROFILE_REFRESH_HOURS
        ):
            return
        try:
            settings = await self._client.async_get_user_settings()
        except SuuntoAppAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except SuuntoAppError as err:
            _LOGGER.debug("Profile fetch failed (non-fatal): %s", err)
            self.health.failed("profile", err, now)
            return
        self.health.ok("profile", now)
        self._profile_fetched_at = now
        self._profile = _profile_bmr(settings, dt_util.now().date())
        self._goals = _profile_goals(settings)

    def _apply_daily_floor(self, activity: dict[str, Any] | None) -> None:
        """Never let today's running totals go backwards (in place).

        `daily_steps` and `daily_energy` are TOTAL_INCREASING, so Home Assistant
        reads any DROP as a meter reset and starts a new cycle: the next full
        reading is added to the long-term sum instead of counted as an increase.
        The 24/7 export is eventually-consistent (same flakiness as the workouts
        list, see WORKOUT_CACHE_GRACE_HOURS), so one short response mid-day used
        to inflate the statistics permanently - reported as "calories keep
        accumulating on every refresh".

        A day total can only grow, so we clamp it to the highest value already
        seen for that date. A new local date starts a fresh (legitimate) cycle.
        """
        if not activity:
            return
        date = activity.get("date")
        if date is None:
            return
        if self._day_peak.get("date") != date:
            self._day_peak = {"date": date}
        for field in ("daily_steps", "daily_energy_kcal", "daily_total_energy_kcal"):
            value = activity.get(field)
            peak = self._day_peak.get(field)
            if value is None:
                continue
            if peak is not None and value < peak:
                _LOGGER.debug(
                    "Activity %s dipped %s -> %s within %s; holding the peak "
                    "(partial export)", field, peak, value, date
                )
                activity[field] = peak
            else:
                self._day_peak[field] = value

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch only the 24/7 activity stream (cheap, changes minute-to-minute)."""
        now = dt_util.utcnow()
        force, self.force_next = self.force_next, False
        if (
            not force
            and self.data is not None
            and _night_pause(
                dt_util.as_local(now),
                dt_util.as_local(self._fetched_at) if self._fetched_at else None,
                NIGHT_PAUSE_FAST_GAP_MINUTES,
            )
        ):
            return self.data
        since = _since_ms(now, ACTIVITY_LOOKBACK_DAYS)
        try:
            activity = await self._client.async_get_wellness("activity", since)
        except SuuntoAppAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except SuuntoAppError as err:
            self.health.failed("activity", err, dt_util.utcnow())
            raise UpdateFailed(str(err)) from err
        self.health.ok("activity", dt_util.utcnow())
        await self._async_refresh_profile()
        normalized = _normalize_activity(activity)
        if normalized is not None:
            normalized["daily_total_energy_kcal"] = _total_energy(
                normalized.get("daily_energy_kcal"),
                (self._profile or {}).get("bmr_kcal"),
                dt_util.now(),
            )
        self._apply_daily_floor(normalized)
        self._fetched_at = now
        return {"activity": normalized, "profile": self._profile, "goals": self._goals}


class SuuntoDailyCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Slow coordinator: sleep, recovery, workouts, stats + derived metrics."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: SportsTrackerClient,
        scan_interval: timedelta,
    ) -> None:
        """Initialize the history coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name="Suunto daily",
            update_interval=scan_interval,
            config_entry=entry,
        )
        self._client = client
        # key -> (workout, last_seen): smooths the API's eventually-consistent
        # workouts list so a transiently-missing workout doesn't drop sensors.
        self._workout_cache: dict[str, tuple[dict[str, Any], datetime]] = {}
        # Last seen VO2max / fitness age. Suunto only derives them from runs and
        # walks, so on a cycling-heavy account they can age out of the fetch
        # window entirely; holding the last reading keeps the sensors populated
        # (their `measured_at` attribute shows how old it is).
        self._last_fitness: dict[str, Any] | None = None
        # All-time personal records (longest streak, fastest pace, biggest
        # climb, longest/farthest/hardest single workout). A record can hide
        # anywhere in the account's history, so this is seeded by the deep scan
        # (_async_deep_scan) and then merged with every window (_merge_records).
        self._last_records: dict[str, Any] | None = None
        # Same personal-records shape, scoped to the current calendar year.
        # Unlike the calendar-month version (records_month, no seeding needed -
        # a month always fits inside the normal 90-day window), a year does
        # not, so it comes from the deep scan too. _records_year is the
        # calendar year the year data below covers, set only by a SUCCESSFUL
        # scan (or a stored one of the same year): until then the year sensors
        # read unknown. Never the 90-day window alone - the year totals are
        # TOTAL_INCREASING, so an undercount there reads to Home Assistant as
        # a meter reset and corrupts their long-term sums for good.
        self._last_records_year: dict[str, Any] | None = None
        self._records_year: int | None = None
        # key -> _year_entry(workout), for this calendar year only - a plain
        # year-to-date totals snapshot (distance/time/energy/workout count,
        # for a "year in review" card) needs the actual workouts, not just
        # PRs, and a dict keyed by `key` is what lets the deep-scan seed and
        # every cycle's fresh window coexist without double-counting an
        # overlapping workout (see _async_update_data).
        self._year_workouts_cache: dict[str, dict[str, Any]] = {}
        # When the deep scan last succeeded; redone after DEEP_SCAN_REFRESH_DAYS.
        self._seeded_at: datetime | None = None
        # The seeds above plus the go-forward-only results below (best efforts,
        # decoupling) survive a restart in this Store. Loaded on the first
        # update, saved only when its content changed.
        self._store: Store[dict[str, Any]] = Store(
            hass, STORE_VERSION, f"{DOMAIN}.history.{entry.entry_id}"
        )
        self._store_loaded = False
        self._store_saved: dict[str, Any] | None = None
        # suffix -> hour -> values of the last statistics import, so only
        # changed rows are sent to the recorder (statistics.changed_rows).
        self._stats_sent: dict[str, dict[datetime, Any]] = {}
        # Last known watch model (SummaryExtension.gear), held the same way as
        # fitness above - not every workout has one (manual entries), and a fresh
        # install has none until its first fetch completes.
        self._last_device: dict[str, Any] | None = None
        # Workout keys already reported on the event bus. None = never populated,
        # i.e. the next cycle only seeds it (see EVENT_NEW_WORKOUT): the fetch
        # window is 90 days, so firing on first run would replay months of
        # history as "new". Kept in the history Store, so a workout that synced
        # while Home Assistant was off is still announced after the restart;
        # only a fresh install (or one upgraded from before 1.0.38) seeds.
        self._known_workout_keys: set[str] | None = None
        # Newest sleep night already announced via EVENT_WOKE_UP, seeded on the
        # first cycle when the Store has none (same reasoning as the keys).
        self._known_night: date | None = None
        self._night_seeded = False
        # Events found before Home Assistant has started (the first refresh runs
        # during the start, before automations arm their triggers): held, saved
        # with the Store, and fired once it has started (async_fire_event).
        self._held_events: list[tuple[str, dict[str, Any]]] = []
        self._fire_held_at_start: CALLBACK_TYPE | None = None
        # Per-stream success/failure record (health.py), shared with the fast
        # coordinator by __init__.py; Repairs notices from _update_stream_issues.
        self.health = StreamHealth()
        # Workout keys in this cycle's fetch window (what the Store keeps).
        self._window_keys: set[str] = set()
        # "key:lastModified" -> normalized workout. The raw records are immutable
        # unless the user edits the workout, and `lastModified` changes when they
        # do, so an unchanged record is normalized once instead of on every
        # cycle (the 90-day window holds hundreds of them).
        self._norm_cache: dict[str, dict[str, Any]] = {}
        # key -> dense HR samples [(ts, bpm)]: a workout's heartrates are
        # immutable once uploaded, so cache them and only fetch /data for new
        # workouts instead of re-downloading the whole window every cycle.
        self._workout_hr_cache: dict[str, list[tuple[datetime, float]]] = {}
        # key -> normalized lap splits, fetched from the same /data response as
        # the HR cache above (same immutability reasoning).
        self._workout_laps_cache: dict[str, list[dict[str, Any]]] = {}
        # key -> downsampled [[lat, lon, speed_kmh], ...] route, from the same
        # /data response's ``locations`` rows (position + speed together - see
        # _normalize_route). Only ever read for the most recent workout, but
        # cached for every fetched key here, same as HR/laps above.
        self._workout_route_cache: dict[str, list[list[float]]] = {}
        # label ("1k"/"5k"/...) -> {value: seconds, key, activity, start_time}
        # personal best from the SAME /data fetch above. Deliberately NOT
        # seeded via a deep scan (unlike the all-time/year records) - a best
        # effort needs a per-workout /data fetch, not just the already-bulk-
        # fetched workout list, so scanning the whole history would cost one
        # extra API call per past running workout. Checked ONLY the first
        # time a workout's /data is ever fetched (i.e. when its key is new to
        # _workout_hr_cache), so this fills in "from now on", not
        # retroactively - see the fetch loop in _async_update_statistics.
        # Kept in the history Store: it cannot be rebuilt after a restart.
        self._best_efforts: dict[str, dict[str, Any]] = {}
        # key -> aerobic decoupling of that workout, computed once from the
        # same /data fetch (see patterns.aerobic_decoupling). Kept for the
        # newest DECOUPLING_HISTORY eligible workouts so the sensor can show
        # a trend; in the history Store for the same reason as best efforts.
        self._decoupling: dict[str, dict[str, Any]] = {}
        # sport -> slot of the cards' sport palette, kept for good in the
        # history Store (see _assign_sport_palette).
        self._sport_palette: dict[str, int] = {}
        # Last raw sleep export fetch (per-record timestamp/isNap/duration/...),
        # kept only for diagnostics.py - lets a downloaded diagnostics bundle
        # show exactly why sleep_duration/nap_duration bucketed the way they
        # did, without needing another live account to reproduce a report.
        self.last_sleep_raw: list[dict[str, Any]] = []
        # Last non-empty sleep/recovery exports. The 24/7 backend throws the
        # odd transient 500 (seen live 2026-09-21), and an empty 60-day sleep
        # or 5-day recovery window is never a real answer for an account that
        # had data an hour ago - hold the previous one instead of blanking every
        # sleep/recovery/readiness sensor for a cycle. In-memory only.
        self._last_good_sleep: list[dict[str, Any]] = []
        self._last_good_recovery: list[dict[str, Any]] = []
        # The 24/7 activity export the statistics import fetched this cycle,
        # reused to tell a finished night from a brief wake (steps after the
        # wake time). None until the first successful fetch.
        self._last_activity: list[dict[str, Any]] | None = None
        # Fewer requests: when the whole workouts window and the lifetime
        # totals were last fetched (see _workouts_full_due / _stats_due), the
        # held totals, the workout keys they were fetched for, and whether to
        # fetch them once more after a new workout. Plus the night pause and
        # the one-shot flag of the Sync now button, as on the live coordinator.
        self._workouts_full_at: datetime | None = None
        self._stats_raw: dict[str, Any] = {}
        self._stats_at: datetime | None = None
        self._stats_keys: set[str] = set()
        self._stats_recheck = False
        self._fetched_at: datetime | None = None
        self.force_next = False
        # Newest data time seen across the streams (see _newest_data_time).
        # Only moves forward, so one short, eventually-consistent export cannot
        # make the watch look unsynced.
        self._last_sync: datetime | None = None

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch history streams + workouts and build the daily-metrics payload."""
        now = dt_util.utcnow()
        force, self.force_next = self.force_next, False
        if (
            not force
            and self.data is not None
            and _night_pause(
                dt_util.as_local(now),
                dt_util.as_local(self._fetched_at) if self._fetched_at else None,
                NIGHT_PAUSE_DAILY_GAP_MINUTES,
            )
        ):
            return self.data
        if not self._store_loaded:
            self._store_loaded = True
            await self._async_load_store()

        # Fetch the independent endpoints concurrently. return_exceptions keeps a
        # single flaky stream from blanking everything: a failed stream falls
        # back to empty while the others still update. Workouts: only the
        # newest WORKOUTS_RECENT_DAYS unless the whole window is due; the cache
        # in _merge_workouts holds the older ones in between.
        full_workouts = _workouts_full_due(
            now, self._workouts_full_at, not self._workout_cache, force
        )
        labels = ("sleep", "recovery", "workouts")
        results = await asyncio.gather(
            self._client.async_get_wellness("sleep", _since_ms(now, SLEEP_LOOKBACK_DAYS)),
            self._client.async_get_wellness(
                "recovery", _since_hour_ms(now, RECOVERY_LOOKBACK_DAYS)
            ),
            self._client.async_get_workouts(
                _since_ms(
                    now, WORKOUTS_LOOKBACK_DAYS if full_workouts else WORKOUTS_RECENT_DAYS
                )
            ),
            return_exceptions=True,
        )

        data: dict[str, list] = {}
        errors = 0
        for label, result in zip(labels, results):
            if isinstance(result, SuuntoAppAuthError):
                raise ConfigEntryAuthFailed(str(result)) from result
            if isinstance(result, SuuntoAppError):
                _LOGGER.warning("Suunto '%s' fetch failed: %s", label, result)
                self.health.failed(label, result, now)
                data[label] = []
                errors += 1
            elif isinstance(result, BaseException):
                raise result  # unexpected error - don't swallow it
            else:
                self.health.ok(label, now)
                data[label] = result

        # Only fail when every endpoint errored (empty-but-successful is valid).
        if errors == len(labels):
            self._update_stream_issues(now)
            raise UpdateFailed("All Suunto endpoints failed this cycle")
        self._fetched_at = now

        sleep, recovery, workouts = data["sleep"], data["recovery"], data["workouts"]
        if full_workouts and workouts:
            # An empty answer is more likely a flaky fetch than an account with
            # no workouts in 90 days: then the whole window is tried again.
            self._workouts_full_at = now
        if sleep:
            self._last_good_sleep = sleep
        else:
            sleep = self._last_good_sleep
        if recovery:
            self._last_good_recovery = recovery
        else:
            recovery = self._last_good_recovery
        self.last_sleep_raw = sleep

        # Smooth the eventually-consistent workouts list: re-add any workout that
        # was present recently but is transiently missing this cycle, so every
        # workout-derived sensor stays stable through an upstream hiccup.
        workouts = self._merge_workouts(workouts, now)

        # Lifetime stats - username comes from a workout record so a cached
        # session (no fresh login) still works. Only fetched when due
        # (_stats_due); otherwise, and after a failed fetch, the held totals.
        keys_now = {w["key"] for w in workouts if w.get("key")}
        new_keys = bool(keys_now - self._stats_keys) and bool(self._stats_keys)
        username = workouts[0].get("username") if workouts else None
        if username and _stats_due(
            now,
            self._stats_at,
            bool(self._stats_raw),
            new_keys,
            self._stats_recheck,
            force,
        ):
            try:
                self._stats_raw = await self._client.async_get_stats(username)
                self.health.ok("stats", now)
                self._stats_at = now
                self._stats_keys = keys_now
                # The totals can lag behind the workouts list: once more next cycle.
                self._stats_recheck = new_keys
            except SuuntoAppAuthError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except SuuntoAppError as err:
                _LOGGER.debug("Stats fetch failed (non-fatal): %s", err)
                self.health.failed("stats", err, now)
        stats = self._stats_raw

        # Counts are filtered explicitly: the fetch window is 90 days (needed for
        # the training-load model), so len(workouts) is NOT a 30-day count.
        now_ms = int(now.timestamp() * 1000)
        week_ago = now_ms - 7 * 86_400_000
        month_ago = now_ms - 30 * 86_400_000
        recent = [w for w in workouts if (w.get("startTime") or 0) >= week_ago]
        count_7d = len(recent)
        count_30d = sum(1 for w in workouts if (w.get("startTime") or 0) >= month_ago)

        sleep_norm = _normalize_sleep(sleep)
        if sleep_norm:
            sleep_norm["stale"] = not _sleep_is_current(sleep_norm["night"], now)
            sleep_norm["finished"] = _night_finished(
                sleep_norm["night"], sleep_norm.get("wake_time")
            )
        # Only a current night may speak for "today" (readiness, unusual
        # recovery). The sleep sensors themselves keep showing the newest night
        # they have, with its date and the stale flag as attributes.
        fresh_sleep = sleep_norm if sleep_norm and not sleep_norm["stale"] else None
        nap_norm = _normalize_nap(sleep)
        recovery_norm = _normalize_recovery(recovery)

        # --- Training load (CTL/ATL/TSB + ACWR) from per-workout TSS history ---
        today = dt_util.now().date()
        daily_tss: dict[Any, float] = defaultdict(float)
        for w in workouts:
            score = _as_float((w.get("tss") or {}).get("trainingStressScore"))
            start = w.get("startTime")
            if score and start:
                day = dt_util.as_local(
                    datetime.fromtimestamp(int(start) / 1000, tz=timezone.utc)
                ).date()
                daily_tss[day] += score
        load = metrics.training_load(daily_tss, today)
        load["acwr"] = metrics.acwr(daily_tss, today)
        load["suggestion"] = metrics.training_suggestion(load["tsb"], load["acwr"])

        # --- HRV / resting-HR baselines + readiness from the sleep series ---
        nights = _sleep_series(sleep)
        hrv_mean, hrv_sd = metrics.baseline_stats([n["hrv"] for n in nights])
        rhr_mean, rhr_sd = metrics.baseline_stats([n["rhr"] for n in nights])
        latest_hrv = sleep_norm["avg_hrv_ms"] if sleep_norm else None
        latest_rhr = sleep_norm["min_hr_bpm"] if sleep_norm else None
        fresh_hrv = fresh_sleep["avg_hrv_ms"] if fresh_sleep else None
        fresh_rhr = fresh_sleep["min_hr_bpm"] if fresh_sleep else None
        baseline = {
            "hrv_baseline": hrv_mean,
            "hrv_status": metrics.hrv_status(latest_hrv, hrv_mean, hrv_sd),
            "resting_hr": latest_rhr,
            "resting_hr_baseline": rhr_mean,
            # With a stale night, readiness reweights onto recovery balance alone
            # (metrics.readiness skips missing parts) instead of scoring today
            # on an old night.
            "readiness": metrics.readiness(
                latest_hrv=fresh_hrv,
                baseline_hrv=hrv_mean,
                latest_rhr=fresh_rhr,
                baseline_rhr=rhr_mean,
                sleep_hours=fresh_sleep["duration_hours"] if fresh_sleep else None,
                balance_pct=recovery_norm["balance_pct"] if recovery_norm else None,
            ),
            "unusual_recovery": metrics.unusual_recovery(
                latest_hrv=fresh_hrv,
                baseline_hrv=hrv_mean,
                hrv_sd=hrv_sd,
                latest_rhr=fresh_rhr,
                baseline_rhr=rhr_mean,
                rhr_sd=rhr_sd,
            ),
            "sleep_night": sleep_norm["night"] if sleep_norm else None,
            "sleep_stale": sleep_norm["stale"] if sleep_norm else None,
        }

        # --- Weekly volume ---
        weekly = {
            "distance_km": round(
                sum(_as_float(w.get("totalDistance")) or 0 for w in recent) / 1000, 1
            ),
            "time_hours": round(
                sum(_as_float(w.get("totalTime")) or 0 for w in recent) / 3600, 1
            ),
        }

        # Hourly long-term statistics for the fast-changing metrics. Auxiliary:
        # an import hiccup must never blank the normal data update (but a real
        # auth failure still surfaces for the reauth flow).
        # The best efforts as they stood before this cycle's /data fetches
        # (inside the statistics import) could improve them: see _broken_records.
        efforts_before = dict(self._best_efforts)
        try:
            await self._async_update_statistics(
                workouts=workouts,
                recovery=recovery,
                sleep=sleep,
                daily_tss=daily_tss,
                today=today,
                baseline_hrv=hrv_mean,
                baseline_rhr=rhr_mean,
            )
        except SuuntoAppAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except Exception:  # noqa: BLE001 - statistics are best-effort
            _LOGGER.exception("Hourly statistics import failed (non-fatal)")

        # When the watch last synced, from the newest data in every stream
        # (including the activity export the statistics import just fetched),
        # plus a Repairs notice while that is over SYNC_STALE_HOURS old.
        newest = _newest_data_time(sleep, recovery, self._last_activity, workouts)
        if newest is not None and (self._last_sync is None or newest > self._last_sync):
            self._last_sync = newest
        sync = _sync_snapshot(self._last_sync, now)
        self._update_sync_issue(sync)
        self._update_stream_issues(now)

        # Rolling 7-day step total, read back from the "steps" statistic the
        # import above just refreshed. Best-effort, same reasoning as the
        # import itself: a read hiccup (e.g. recorder not ready right after
        # startup) should leave this absent, not break the whole update.
        try:
            weekly["steps"] = await self._async_weekly_steps(now)
        except Exception:  # noqa: BLE001 - enrichment only, never fatal
            _LOGGER.debug("Weekly steps lookup failed (non-fatal)", exc_info=True)

        # Full normalized list (for the workouts calendar) + a compact recent
        # slice (for the recent-workouts sensor attribute). Both reuse the 90d
        # list already fetched - no extra requests.
        norm_workouts = self._normalize_workouts(workouts)
        recent_workouts = [
            {
                "start": w["start_time"].isoformat() if w.get("start_time") else None,
                "activity": w.get("activity"),
                "distance_km": (
                    round(w["distance_meters"] / 1000, 1)
                    if w.get("distance_meters")
                    else None
                ),
                "duration_min": w.get("duration_minutes"),
                "avg_hr": w.get("avg_hr_bpm"),
                "max_hr": w.get("max_hr_bpm"),
                "tss": w.get("tss"),
                "pte": w.get("pte"),
                # Route achievements (raw, as Suunto sends them) and the route
                # ranking, for the cards' "What's new" timeline.
                "achievements": w.get("achievements") or None,
                "route_ranking": w.get("route_ranking"),
                # Start GPS (None for indoor workouts) - for a map/marker template.
                "start_lat": w.get("start_lat"),
                "start_lon": w.get("start_lon"),
                # Running dynamics - already computed per-workout for
                # last_cadence/last_stride, None outside FOOT_ACTIVITY_IDS.
                "cadence_spm": w.get("cadence_spm"),
                "stride_length_m": w.get("stride_length_m"),
            }
            for w in norm_workouts[:RECENT_WORKOUTS_LIMIT]
        ]

        # A fragment ending after EARLIEST_WAKE_HOUR can still be a brief wake
        # in the middle of sleep. Only call the night finished once the watch
        # has seen the athlete walking after it. Without an activity export
        # (fetch failed since startup) the hour rule alone decides.
        if (
            sleep_norm
            and sleep_norm["finished"]
            and self._last_activity is not None
            and _steps_since(self._last_activity, sleep_norm["wake_time"]) < AWAKE_MIN_STEPS
        ):
            sleep_norm["finished"] = False

        self._fire_woke_up_event(sleep_norm, baseline)

        # The deep history scan (_async_deep_scan): when nothing is stored yet,
        # when the stored seed is older than DEEP_SCAN_REFRESH_DAYS, and at a
        # New Year's rollover. One scan feeds VO2max, the all-time records and
        # the year below. None when it was not due, or failed (then it is
        # simply tried again next cycle).
        year_start = today.replace(month=1, day=1)
        deep: list[dict[str, Any]] | None = None
        if (
            self._seeded_at is None
            or now - self._seeded_at > timedelta(days=DEEP_SCAN_REFRESH_DAYS)
            or self._records_year != today.year
        ):
            deep = await self._async_deep_scan(now)
            if deep is not None:
                self._seeded_at = now
        deep_norm = [_normalize_workout(w) for w in deep] if deep is not None else None

        # VO2max only comes from runs and walks, so a rider can easily go a year
        # without one: the deep scan reaches further back, and the last reading
        # is held (and stored) in between.
        fitness = _fitness_snapshot(workouts)
        if fitness is None and deep is not None:
            fitness = _fitness_snapshot(deep)
        if fitness is not None:
            self._last_fitness = fitness

        # Watch model for the device registry entry. A fresh install has none
        # until the first fetch completes, and a rider who switches watches
        # should see the change reflected - both handled by only pushing a
        # registry update when the detected model actually differs.
        if (device := _device_snapshot(norm_workouts)) is not None:
            if device != self._last_device:
                self._sync_device_registry(device)
            self._last_device = device

        # Current active streak - a different question from training_records'
        # "longest streak ever": how many days in a row right now. Always
        # recomputed fresh (never seeded/merged like the PRs below), since it
        # must reset to 0 the moment a day is skipped. The 90-day window is
        # far more than any realistic streak needs.
        current_streak = _current_streak(norm_workouts, today)

        # All-time personal records. The normal 90-day window can only ever
        # improve a record (a genuinely new PR set today); anything a record
        # could hold from further back comes from the deep scan and is then
        # kept, since _merge_records keeps the better of the two every cycle.
        # A fresh scan REPLACES what was held, so a record from a workout
        # deleted in the app does not outlive the next rescan.
        current_records = _records_snapshot(norm_workouts)
        records_before = self._last_records
        if deep_norm is not None:
            self._last_records = _merge_records(
                _records_snapshot(deep_norm), current_records
            )
        else:
            self._last_records = _merge_records(self._last_records, current_records)

        # This calendar month's personal records - same shape as the all-time
        # ones above, but always derived fresh from the current window (no
        # seeding/merging needed, see _workouts_since) so it quietly resets on
        # the 1st of each month.
        this_months_window = _workouts_since(norm_workouts, today.replace(day=1))
        records_month = _records_snapshot(this_months_window)
        # Plain month-to-date totals - same shape/purpose as year_totals below,
        # but no seeding needed (a month always fits inside the 90-day window).
        month_totals = _period_totals_snapshot(this_months_window)

        # This calendar year's personal records and totals. A year does NOT
        # fit inside the normal 90-day window the way a month does, so January
        # through the window's edge comes from the deep scan, and the current
        # window is merged on top every cycle after that.
        if deep_norm is not None:
            year_seed = _workouts_since(deep_norm, year_start)
            self._records_year = today.year
            self._last_records_year = _records_snapshot(year_seed)
            self._year_workouts_cache = {
                w["key"]: _year_entry(w) for w in year_seed if w.get("key")
            }
        year_workouts: list[dict[str, Any]] | None = None
        year_totals: dict[str, Any] | None = None
        if self._records_year == today.year:
            this_years_window = _workouts_since(norm_workouts, year_start)
            self._last_records_year = _merge_records(
                self._last_records_year, _records_snapshot(this_years_window)
            )
            # Plain year-to-date totals (distance/time/energy/workout count) -
            # a different shape from the PRs above, since a SUM can't be merged
            # the way "keep the better PR" can: two overlapping sources would
            # double-count a workout present in both. Keying this cache by
            # workout `key` sidesteps that - the deep scan seeds it, and every
            # cycle's current window just overwrites/adds by key, so a workout
            # counted in both never contributes twice.
            for w in this_years_window:
                if key := w.get("key"):
                    self._year_workouts_cache[key] = _year_entry(w)
            year_workouts = list(self._year_workouts_cache.values())
            year_totals = _period_totals_snapshot(year_workouts)
        else:
            # No successful scan for this year yet (failed, or the stored year
            # is last year's): unknown, never the 90-day window alone, since
            # the year totals are TOTAL_INCREASING (see _records_year).
            self._records_year = None
            self._last_records_year = None
            self._year_workouts_cache = {}

        # Personal records the recent workouts just broke, then the events:
        # each new workout lists the records it broke, and every record gets
        # its own event too (after the workout's, so a notification can tell
        # the story in order).
        record_cutoff = now - timedelta(days=NEW_WORKOUT_MAX_AGE_DAYS)
        broken = _broken_records(
            records_before,
            self._last_records,
            efforts_before,
            self._best_efforts,
            {
                w["key"]: w
                for w in norm_workouts
                if w.get("key") and w.get("start_time") and w["start_time"] >= record_cutoff
            },
        )
        records_by_key: dict[str, list[str]] = defaultdict(list)
        for record in broken:
            name = record["record"]
            if record.get("distance"):
                name = f"{name}_{record['distance']}"
            records_by_key[record["key"]].append(name)
        # Let automations react to a finished workout without polling a sensor.
        self._fire_new_workout_events(norm_workouts, records_by_key)
        self._fire_record_events(broken)

        # Lap splits for the last workout only (from the cache
        # _async_update_statistics just populated). Built as a shallow copy
        # rather than mutated onto norm_workouts[0] directly, since that dict
        # is shared with self._norm_cache and stays there even after a newer
        # workout takes over index 0 - mutating it would leak a stale "laps"
        # key onto an object nothing reads it from anymore.
        last_workout = norm_workouts[0] if norm_workouts else None
        if last_workout is not None:
            start = last_workout.get("start_time")
            last_workout = {
                **last_workout,
                "laps": self._workout_laps_cache.get(last_workout.get("key"), []),
                # Whole local days since the last workout started (0 = today).
                # Computed fresh each cycle rather than cached on the workout
                # itself, since it depends on "today" - caching it on the
                # normalized-workout dict (reused across cycles via
                # _norm_cache) would freeze it at the value from whichever
                # cycle first normalized that record.
                "days_since": (
                    (today - dt_util.as_local(start).date()).days
                    if start
                    else None
                ),
                # Full GPS track (with per-point speed) for a route card,
                # from the SAME /data fetch "laps" above already reads -
                # see _workout_route_cache / _normalize_route.
                "route": self._workout_route_cache.get(last_workout.get("key"), []),
            }

        # Sleep timing patterns and personal "with vs without" comparisons,
        # all from the 60-night sleep series and the 90-day workouts we
        # already hold - no extra requests.
        timings = _sleep_timings(sleep)
        bed_by_night = {
            t["night"]: min(start for start, _ in t["intervals"]) for t in timings
        }
        insights = patterns.personal_insights(
            [
                {
                    "night": n["date"],
                    "hrv": n["hrv"],
                    "rhr": n["rhr"],
                    "hours": n["duration_h"],
                    "bed_min": bed_by_night.get(n["date"]),
                }
                for n in nights
            ],
            _training_days(norm_workouts),
            self.hass.config.language,
            workouts=[
                {
                    "activity_id": w.get("activity_id"),
                    "activity": w.get("activity"),
                    "temp_c": w.get("weather_temp_c"),
                    "speed_kmh": w.get("avg_speed_kmh"),
                    "hr": w.get("avg_hr_bpm"),
                    "minutes": w.get("duration_minutes"),
                }
                for w in norm_workouts
            ],
        )
        decoupling_history = sorted(
            self._decoupling.values(), key=lambda d: d["start_time"], reverse=True
        )

        options = self.config_entry.options if self.config_entry else {}
        litres = _as_float(options.get(CONF_FUEL_CONSUMPTION)) or DEFAULT_FUEL_CONSUMPTION
        price = _as_float(options.get(CONF_FUEL_PRICE))
        if price is None:
            price = DEFAULT_FUEL_PRICE
        stats_norm = _normalize_stats(stats)
        sports = self._sport_colors(
            [a.get("activity") for a in (stats_norm or {}).get("by_activity") or []]
            + [w.get("activity") for w in norm_workouts],
            options.get(CONF_SPORT_COLORS),
        )
        self._save_store()

        return {
            # Commutes (Suunto's COMMUTE tag) this month / this year, with the
            # fuel, money and CO2 the car would have cost.
            "commute": {
                "month": _commute_snapshot(this_months_window, litres, price),
                "year": (
                    _commute_snapshot(year_workouts, litres, price)
                    if year_workouts is not None
                    else None
                ),
            },
            # Each sport's colour in the cards: the palette slot and your
            # own colours from Configure.
            "sports": sports,
            "gear": _gear_snapshot(
                options.get(CONF_GEAR) or [],
                (stats_norm or {}).get("by_activity"),
            ),
            "forecast": metrics.form_forecast(daily_tss, today, FORECAST_DAYS),
            "brief": daily_brief(
                language=self.hass.config.language,
                sleep_hours=sleep_norm["duration_hours"] if sleep_norm else None,
                # Strict: within the readiness grace period the night before
                # last would otherwise be quoted as last night's sleep.
                sleep_stale=not is_last_night(sleep_norm["night"], now) if sleep_norm else None,
                hrv_status=baseline["hrv_status"],
                readiness=baseline["readiness"],
                tsb=load["tsb"],
                suggestion=load["suggestion"],
            ),
            "sleep": sleep_norm,
            "sleep_regularity": patterns.sleep_regularity(timings),
            "social_jetlag": patterns.social_jetlag(timings),
            "insights": insights,
            "decoupling": (
                {**decoupling_history[0], "history": decoupling_history}
                if decoupling_history
                else None
            ),
            # Per-night HRV / resting HR / duration (oldest first), the same
            # series the baselines come from - read by the AI insight.
            "sleep_history": nights,
            "nap": nap_norm,
            "recovery": recovery_norm,
            # Minutes per stress state (Suunto's "Resources"), today so far and
            # yesterday complete, from the 30-minute recovery stream.
            "stress": {
                "today": _stress_breakdown(recovery, today),
                "yesterday": _stress_breakdown(recovery, today - timedelta(days=1)),
            },
            "sync": sync,
            "fitness": self._last_fitness,
            "device": self._last_device,
            "records": self._last_records,
            "current_streak": current_streak,
            "records_month": records_month,
            "month_totals": month_totals,
            "best_efforts": self._best_efforts,
            "records_year": self._last_records_year,
            "year_totals": year_totals,
            "workout": last_workout,
            "workouts": norm_workouts,
            "recent_workouts": recent_workouts,
            "stats": stats_norm,
            "load": load,
            "baseline": baseline,
            "weekly": weekly,
            "count_7d": count_7d,
            "count_30d": count_30d,
        }

    def _update_stream_issues(self, now: datetime) -> None:
        """A Repairs notice per stream failing nonstop for STREAM_ISSUE_HOURS
        (health.py), gone with its next success. Covers both coordinators of
        the entry, as they share one StreamHealth."""
        if self.config_entry is None:
            return
        failing = self.health.failing(now)
        for name in self.health.known():
            issue_id = f"stream_failing_{self.config_entry.entry_id}_{name}"
            stream = failing.get(name)
            if stream is None:
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
                continue
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="stream_failing",
                translation_placeholders={
                    "account": self.config_entry.title,
                    "stream": STREAMS.get(name, name),
                    "since": dt_util.as_local(stream.failing_since).strftime("%Y-%m-%d %H:%M"),
                    "hours": str(round((now - stream.failing_since).total_seconds() / 3600)),
                    "error": stream.last_error or "-",
                    "last_success": (
                        dt_util.as_local(stream.last_success).strftime("%Y-%m-%d %H:%M")
                        if stream.last_success
                        else "-"
                    ),
                },
            )

    def _sport_colors(self, sports: list[str | None], option: str | None) -> dict[str, Any]:
        """Palette slots for every sport seen (new ones assigned and stored)
        and the Sport colours option matched against them, with a Repairs
        notice naming the lines that match nothing. Matched against every
        sport ever seen, not this cycle's list, so a failed stats fetch does
        not turn every line into an unmatched one."""
        palette = _assign_sport_palette(self._sport_palette, [s for s in sports if s])
        if palette != self._sport_palette:
            self._sport_palette = palette
            self._save_store()
        colors, unmatched = _parse_sport_colors(option, list(palette))
        if self.config_entry is not None:
            issue_id = f"sport_colors_unmatched_{self.config_entry.entry_id}"
            if unmatched:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    issue_id,
                    # The fix edits the option right there (repairs.py).
                    is_fixable=True,
                    data={"entry_id": self.config_entry.entry_id},
                    severity=ir.IssueSeverity.WARNING,
                    translation_key="sport_colors_unmatched",
                    translation_placeholders={
                        "account": self.config_entry.title,
                        "lines": ", ".join(unmatched),
                        "sports": ", ".join(sorted(palette)),
                    },
                )
            else:
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        return {"palette": palette, "colors": colors, "unmatched": unmatched}

    def _update_sync_issue(self, sync: dict[str, Any] | None) -> None:
        """Raise or clear the "watch has not synced" Repairs notice."""
        if self.config_entry is None:
            return
        issue_id = f"watch_not_synced_{self.config_entry.entry_id}"
        if sync is None or not sync["stale"]:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="watch_not_synced",
            translation_placeholders={
                "account": self.config_entry.title,
                "last_sync": dt_util.as_local(sync["last_sync"]).strftime("%Y-%m-%d %H:%M"),
                "hours": str(round(sync["hours_ago"])),
            },
        )

    def _sync_device_registry(self, device: dict[str, Any]) -> None:
        """Push a freshly-detected watch model into the device registry.

        Entities read ``suunto_device_info()`` (see __init__.py) only once, at
        startup - so an account with no workout history yet, or a rider who
        just switched watches, would otherwise show the generic "Suunto App
        (unofficial)" model forever. The device is looked up by its existing
        identifier rather than assumed to exist, since this can run before any
        entity has registered it (e.g. right after the very first fetch).

        ``async_get_device_by_identifier`` only exists from HA 2026.8.0
        onward; the manifest supports much older cores, and this runs on
        (virtually) every startup for any account with gear-tagged workout
        history, since ``_last_device`` resets to None each time the
        coordinator is recreated. On an older core this attribute simply
        isn't there - fall back to the deprecated ``async_get_device``
        (works fine until its removal in 2027.8.0) instead of raising
        AttributeError and taking the whole update down with it. Real-world
        bug: this crashed the daily coordinator on every refresh for anyone
        not yet on 2026.8.0, reported as "all entities unknown" (GitHub #4).
        """
        if self.config_entry is None:
            return
        registry = dr.async_get(self.hass)
        entry_id = self.config_entry.entry_id
        get_by_identifier = getattr(registry, "async_get_device_by_identifier", None)
        if get_by_identifier is not None:
            entry = get_by_identifier((DOMAIN, entry_id), entry_id)
        else:
            entry = registry.async_get_device(identifiers={(DOMAIN, entry_id)})
        if entry is None:
            return
        registry.async_update_device(
            entry.id,
            model=device["model"],
            manufacturer=device.get("manufacturer") or "Suunto",
        )

    async def _async_deep_scan(self, now: datetime) -> list[dict[str, Any]] | None:
        """Fetch FITNESS_LOOKBACK_DAYS of raw workouts, or None if it failed.

        One scan feeds every seed: VO2max / fitness age (only from runs and
        walks, so it can be far back), the all-time records (a record can hide
        anywhere in the history) and this year's records and totals (a year
        does not fit in the 90-day window). It used to be three separate scans
        on every restart; now it runs once, its result goes into the Store,
        and it is redone only after DEEP_SCAN_REFRESH_DAYS or a New Year.

        Best-effort: a failure must never disturb the data update, so API
        errors are swallowed (auth included - the normal fetch already
        surfaces a genuine auth problem) and the caller retries next cycle.
        """
        try:
            deep = await self._client.async_get_workouts(
                _since_ms(now, FITNESS_LOOKBACK_DAYS), max_pages=12
            )
        except SuuntoAppError as err:
            _LOGGER.debug("Deep history scan failed (non-fatal): %s", err)
            return None
        _LOGGER.debug(
            "Deep history scan: %d workouts in %d days", len(deep), FITNESS_LOOKBACK_DAYS
        )
        return deep

    async def _async_load_store(self) -> None:
        """Restore the seeds and go-forward results kept in ``self._store``.

        Anything unreadable or of the wrong shape is ignored: the deep scan
        then simply runs again, and best efforts start over as before.
        """
        try:
            stored = await self._store.async_load()
        except Exception:  # noqa: BLE001 - a broken file must not block setup
            _LOGGER.warning("Suunto history store unreadable, rebuilding it", exc_info=True)
            return
        if not isinstance(stored, dict):
            return
        data = _decode_store(stored)
        if isinstance(fitness := data.get("fitness"), dict):
            self._last_fitness = fitness
        if isinstance(palette := stored.get("sport_palette"), dict):
            self._sport_palette = {
                str(sport): slot
                for sport, slot in palette.items()
                if isinstance(slot, int) and 1 <= slot <= SPORT_PALETTE_SIZE
            }
        if isinstance(records := data.get("records"), dict):
            self._last_records = records
        if isinstance(efforts := data.get("best_efforts"), dict):
            self._best_efforts = {
                label: pr
                for label, pr in efforts.items()
                if isinstance(pr, dict) and pr.get("value") is not None
            }
        if isinstance(decoupling := data.get("decoupling"), dict):
            self._decoupling = {
                key: item
                for key, item in decoupling.items()
                if isinstance(item, dict) and isinstance(item.get("start_time"), datetime)
            }
        # Year data only counts for the year it was made in; a stale year is
        # dropped here and the rollover rescan rebuilds it.
        year_workouts = data.get("year_workouts")
        if data.get("year") == dt_util.now().year and isinstance(year_workouts, list):
            self._records_year = data["year"]
            records_year = data.get("records_year")
            self._last_records_year = records_year if isinstance(records_year, dict) else None
            self._year_workouts_cache = {
                w["key"]: w
                for w in year_workouts
                if isinstance(w, dict)
                and w.get("key")
                and isinstance(w.get("start_time"), datetime)
            }
        # The scan counts as done only together with what it produced.
        if self._last_records is not None:
            self._seeded_at = _parse_ts(stored.get("seeded_at"))
        # What the events have announced (absent before 1.0.38: seed instead).
        if isinstance(keys := stored.get("known_workout_keys"), list):
            self._known_workout_keys = {key for key in keys if isinstance(key, str)}
        if "known_night" in stored:
            self._night_seeded = True
            try:
                self._known_night = date.fromisoformat(stored["known_night"])
            except (TypeError, ValueError):
                self._known_night = None
        # Held events come from the raw payload: _decode_store would turn
        # their ISO strings (start_time) into datetimes the bus cannot carry.
        held = stored.get("held_events")
        if isinstance(held, list):
            self._held_events = [
                (item["type"], item["data"])
                for item in held
                if isinstance(item, dict)
                and isinstance(item.get("type"), str)
                and isinstance(item.get("data"), dict)
            ]
        self._store_saved = stored
        if self._held_events:
            self._async_fire_held_when_started()

    def _save_store(self) -> None:
        """Queue a Store write when its content changed since the last one."""
        payload = _encode_store(
            {
                "seeded_at": self._seeded_at,
                "fitness": self._last_fitness,
                "records": self._last_records,
                "year": self._records_year,
                "records_year": self._last_records_year,
                "year_workouts": list(self._year_workouts_cache.values()),
                "best_efforts": self._best_efforts,
                "decoupling": self._decoupling,
                "sport_palette": self._sport_palette,
                # Only the keys still in the fetch window (all of them before
                # the first window is known): an older workout can never be
                # announced again anyway (NEW_WORKOUT_MAX_AGE_DAYS).
                "known_workout_keys": (
                    sorted(
                        self._known_workout_keys & self._window_keys
                        if self._window_keys
                        else self._known_workout_keys
                    )
                    if self._known_workout_keys is not None
                    else None
                ),
                "known_night": (
                    self._known_night.isoformat() if self._known_night else None
                ),
                "held_events": [
                    {"type": event_type, "data": event_data}
                    for event_type, event_data in self._held_events
                ],
            }
        )
        if not self._night_seeded:
            del payload["known_night"]  # absent = seed on the next start
        if payload == self._store_saved:
            return
        self._store_saved = payload
        self._store.async_delay_save(lambda: payload, STORE_SAVE_DELAY_S)

    @callback
    def async_fire_event(self, event_type: str, event_data: dict[str, Any]) -> None:
        """Fire one of this integration's bus events, or hold it until started.

        The first refresh runs in async_setup_entry while Home Assistant is
        still starting: automations arm their triggers only at the end of the
        start, so an event fired then (a workout synced while HA was off)
        would reach nobody. Held events go into the Store with the keys they
        announce, so a reload or a stop before the start has finished does
        not lose them: the next setup restores and fires them.
        """
        # While held events still wait for their delay, a new one queues
        # behind them so the order stays.
        if (
            self.hass.state not in (CoreState.not_running, CoreState.starting)
            and not self._held_events
        ):
            self.hass.bus.async_fire(event_type, event_data)
            return
        _LOGGER.debug("Holding %s until Home Assistant has started", event_type)
        self._held_events.append((event_type, event_data))
        self._save_store()
        self._async_fire_held_when_started()

    @callback
    def _async_fire_held_when_started(self) -> None:
        """Fire the held events once Home Assistant has started (at once if it has)."""
        if self._fire_held_at_start is not None:
            return  # already waiting for the start or for the delay
        if self.hass.state not in (CoreState.not_running, CoreState.starting):
            self._async_fire_held_events()
        else:
            self._fire_held_at_start = async_at_started(self.hass, self._async_started)

    @callback
    def _async_started(self, _hass: HomeAssistant) -> None:
        """Home Assistant has started: fire what is held a few seconds later.

        Since Home Assistant 2026.7 automations arm their triggers before
        STARTED; older versions arm them in tasks started BY that event, which
        would not be listening yet if the held events went out in the same
        dispatch. The delay costs nothing on newer versions.
        """
        self._fire_held_at_start = async_call_later(
            self.hass, HELD_EVENTS_DELAY_S, self._async_fire_held_events_later
        )

    @callback
    def _async_fire_held_events_later(self, _now: datetime) -> None:
        self._async_fire_held_events()

    @callback
    def _async_fire_held_events(self) -> None:
        """Fire what was held, in order."""
        self._fire_held_at_start = None
        held, self._held_events = self._held_events, []
        if not held:
            return
        _LOGGER.debug("Home Assistant has started: firing %d held event(s)", len(held))
        for event_type, event_data in held:
            self.hass.bus.async_fire(event_type, event_data)
        self._save_store()
        # Listeners that act after an update (the AI insight on woke-up) saw
        # that update before these events existed: give them another look.
        self.async_update_listeners()

    @callback
    def async_cancel_held_events(self) -> None:
        """Entry unload: fire nothing more; the Store keeps what is held."""
        if self._fire_held_at_start is not None:
            self._fire_held_at_start()
            self._fire_held_at_start = None

    def _normalize_workouts(
        self, workouts: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Normalize the fetched list, reusing records that have not changed.

        Every cycle re-fetches the whole 90-day window, but at most a workout or
        two is ever new; the rest are byte-for-byte the same records that were
        normalized an hour ago (polyline decode, zone thresholds, a few dozen
        conversions each). Caching on ``key`` + ``lastModified`` skips that work
        while still picking up a workout the user edited in the app, since
        editing bumps ``lastModified``.

        A record missing either field is normalized fresh - correctness first,
        and it costs no more than the previous behaviour. The cache is rebuilt
        from this cycle's records, so it cannot outgrow the fetch window.

        The cached dicts are shared between cycles: treat a normalized workout as
        read-only (nothing mutates one today).
        """
        cache: dict[str, dict[str, Any]] = {}
        normalized: list[dict[str, Any]] = []
        for raw in workouts:
            key, modified = raw.get("key"), raw.get("lastModified")
            if not key or modified is None:
                normalized.append(_normalize_workout(raw))
                continue
            token = f"{key}:{modified}"
            entry = cache.get(token) or self._norm_cache.get(token)
            if entry is None:
                entry = _normalize_workout(raw)
            cache[token] = entry
            normalized.append(entry)
        self._norm_cache = cache
        return normalized

    def _fire_new_workout_events(
        self,
        workouts: list[dict[str, Any]],
        records_by_key: dict[str, list[str]] | None = None,
    ) -> None:
        """Fire ``suunto_app_new_workout`` for every not-yet-seen workout.

        The first call on a fresh install only seeds the known-key set, because
        the 90-day fetch window would otherwise announce months of old workouts
        at once. After that the set comes back from the Store on a restart. Events carry the summary an automation is likely to want, so a
        notification can be built without templating over a dozen sensors.

        Note this fires when the workout REACHES US (the daily poll after the
        watch has synced to the Suunto app), not when it ended.
        """
        keys = {w["key"] for w in workouts if w.get("key")}
        if keys:
            self._window_keys = keys
        if not keys:
            # An empty list is almost always a failed or flaky workouts fetch,
            # not an empty account. Seeding from it would mark the whole history
            # as unseen and fire a burst of events on the next good cycle, so
            # treat it as "no information" and leave the known set untouched.
            return
        if self._known_workout_keys is None:
            self._known_workout_keys = keys
            return

        new_keys = keys - self._known_workout_keys
        # Union, not replace: keys are kept even after a workout ages out of the
        # 90-day window, so the eventually-consistent list (see the "notch" bug)
        # cannot re-announce a workout it briefly dropped. A few hundred short
        # strings a year; the Store keeps only those still in the window.
        self._known_workout_keys = keys | self._known_workout_keys
        if not new_keys:
            return

        entry_id = self.config_entry.entry_id if self.config_entry else None
        cutoff = dt_util.utcnow() - timedelta(days=NEW_WORKOUT_MAX_AGE_DAYS)
        announced = 0
        # Oldest first, so a batch that arrives after a long offline stretch
        # reaches automations in the order the workouts actually happened.
        for workout in sorted(
            (w for w in workouts if w.get("key") in new_keys),
            key=lambda w: w.get("start_time") or datetime.min.replace(tzinfo=timezone.utc),
        ):
            start = workout.get("start_time")
            if start is None or start < cutoff:
                continue  # first seen now, but too old to be news
            announced += 1
            self.async_fire_event(
                EVENT_NEW_WORKOUT,
                {
                    "entry_id": entry_id,
                    "key": workout.get("key"),
                    "activity": workout.get("activity"),
                    "activity_id": workout.get("activity_id"),
                    "start_time": start.isoformat() if start else None,
                    "duration_minutes": workout.get("duration_minutes"),
                    "distance_meters": workout.get("distance_meters"),
                    "avg_hr_bpm": workout.get("avg_hr_bpm"),
                    "max_hr_bpm": workout.get("max_hr_bpm"),
                    "tss": workout.get("tss"),
                    "pte": workout.get("pte"),
                    "recovery_time_hours": workout.get("recovery_time_hours"),
                    "tags": workout.get("tags"),
                    # Route rankings ("Fastest time on this route"...).
                    "achievement_count": len(workout.get("achievements") or []),
                    # Personal records this workout broke ("farthest_workout",
                    # "best_effort_5k"...), each also announced on its own as
                    # suunto_app_new_record.
                    "records": list((records_by_key or {}).get(workout.get("key"), [])),
                },
            )
        _LOGGER.debug(
            "Fired %d new-workout event(s) out of %d newly-seen workout(s)",
            announced,
            len(new_keys),
        )

    def _fire_record_events(self, broken: list[dict[str, Any]]) -> None:
        """Fire ``suunto_app_new_record`` once per record in ``broken``
        (see _broken_records), oldest workout first."""
        entry_id = self.config_entry.entry_id if self.config_entry else None
        for record in sorted(broken, key=lambda r: r.get("start_time") or ""):
            self.async_fire_event(EVENT_NEW_RECORD, {"entry_id": entry_id, **record})

    def _fire_woke_up_event(
        self, sleep: dict[str, Any] | None, baseline: dict[str, Any]
    ) -> None:
        """Fire ``suunto_app_woke_up`` once when a new sleep night first arrives.

        Like the workout event, this fires when the night REACHES US - after
        the morning watch sync plus up to one poll - not at the actual wake-up.
        The first cycle with nothing stored only records the newest night, and a
        stale night (see _sleep_is_current) is never announced: an old night
        surfacing late is not "this morning". Neither is a night still in
        progress (see _night_finished): it waits, unrecorded, for the sync
        that brings the rest of it.
        """
        if not sleep or sleep.get("night") is None:
            return
        night = sleep["night"]
        if not self._night_seeded:
            self._night_seeded = True
            # An unfinished night at startup was not announced yet.
            self._known_night = night if sleep.get("finished") else night - timedelta(days=1)
            return
        if self._known_night is not None and night <= self._known_night:
            return
        if sleep.get("stale"):
            self._known_night = night
            return
        if not sleep.get("finished"):
            return
        self._known_night = night
        wake = sleep.get("wake_time")
        self.async_fire_event(
            EVENT_WOKE_UP,
            {
                "entry_id": self.config_entry.entry_id if self.config_entry else None,
                "night": night.isoformat(),
                "wake_time": wake.isoformat() if wake else None,
                "sleep_hours": sleep.get("duration_hours"),
                "sleep_quality_pct": sleep.get("quality_pct"),
                "hrv_ms": sleep.get("avg_hrv_ms"),
                "hrv_status": baseline.get("hrv_status"),
                "resting_hr_bpm": sleep.get("min_hr_bpm"),
                "readiness": baseline.get("readiness"),
            },
        )

    def _merge_workouts(
        self, fresh: list[dict[str, Any]], now: datetime
    ) -> list[dict[str, Any]]:
        """Union the fresh workouts with recently-seen ones (keyed by ``key``).

        Refreshes the cache from this cycle's fetch, then re-adds any cached
        workout that is missing now but was seen within the grace window and is
        still inside the fetch window. Expired entries are dropped, so a
        genuinely deleted workout disappears once it has been absent past grace.
        """
        cutoff = now - timedelta(hours=WORKOUT_CACHE_GRACE_HOURS)
        window_start_ms = _since_ms(now, WORKOUTS_LOOKBACK_DAYS)

        fresh_keys: set[str] = set()
        for workout in fresh:
            key = workout.get("key")
            if key:
                fresh_keys.add(key)
                self._workout_cache[key] = (workout, now)

        merged = list(fresh)
        for key, (workout, seen) in list(self._workout_cache.items()):
            if seen < cutoff:
                del self._workout_cache[key]
                continue
            if key in fresh_keys:
                continue
            if (workout.get("startTime") or 0) >= window_start_ms:
                merged.append(workout)
                _LOGGER.debug("Re-added transiently-missing workout %s", key)

        merged.sort(key=lambda w: w.get("startTime") or 0, reverse=True)
        return merged

    async def _async_update_statistics(
        self,
        *,
        workouts: list[dict[str, Any]],
        recovery: list[dict[str, Any]],
        sleep: list[dict[str, Any]],
        daily_tss: dict[Any, float],
        today: Any,
        baseline_hrv: float | None,
        baseline_rhr: float | None,
    ) -> None:
        """Build statistic samples from activity/recovery/workouts/sleep.

        Sub-daily (hourly buckets): HR merges the 10-min 24/7 stream with the
        ~25 s workout heartrates (more samples just sharpen the hourly
        mean/min/max); steps/energy come from the 24/7 stream ONLY - the workout
        totals already live there, so adding them would double-count the sum;
        recovery balance/stress from the 30-min stream.

        Daily (one point per night/day, for a gap-free backfilled trend): sleep
        duration/HRV/resting-HR/quality/SpO2, the readiness score, the
        CTL/ATL/TSB training-load series, and peak Training Effect/EPOC (the
        day's hardest session, when there was more than one). These are
        derived from data we already fetch, so a late-synced night/day fills
        its point retroactively.
        """
        now = dt_util.utcnow()
        since_ms = _since_hour_ms(now, STATS_LOOKBACK_DAYS)
        try:
            activity = await self._client.async_get_wellness("activity", since_ms)
        except SuuntoAppError as err:
            if not isinstance(err, SuuntoAppAuthError):
                self.health.failed("activity_history", err, now)
            raise
        self.health.ok("activity_history", now)
        self._last_activity = activity

        hr: list[tuple[datetime, float]] = []
        steps: list[tuple[datetime, float]] = []
        energy: list[tuple[datetime, float]] = []
        for rec in activity:
            ts = _parse_ts(rec.get("timestamp"))
            if ts is None:
                continue
            ed = rec.get("entryData") or {}
            hz = _as_float(ed.get("hr"))
            if hz and hz > 0:
                hr.append((ts, hz * 60))  # Hz -> bpm
            step_count = _as_float(ed.get("stepCount"))
            if step_count is not None:
                steps.append((ts, step_count))
            joules = _as_float(ed.get("energyConsumption"))
            if joules is not None:
                energy.append((ts, joules / JOULES_PER_KCAL))  # J -> kcal

        balance: list[tuple[datetime, float]] = []
        stress: list[tuple[datetime, float]] = []
        for rec in recovery:
            ts = _parse_ts(rec.get("timestamp"))
            if ts is None:
                continue
            ed = rec.get("entryData") or {}
            bal = _as_float(ed.get("balance"))
            if bal is not None:
                balance.append((ts, bal * 100))  # 0..1 -> %
            stress_state = _as_float(ed.get("stressState"))
            if stress_state is not None:
                stress.append((ts, stress_state))

        # Dense workout HR for workouts in the window. Heartrates are immutable
        # once uploaded, so only fetch /data for keys we haven't cached yet.
        recent_keys = [
            key
            for w in workouts
            if (w.get("startTime") or 0) >= since_ms and (key := w.get("key"))
        ]
        # The most recent workout's laps must always be available for
        # last_workout_laps regardless of the statistics window - a rider who
        # hasn't synced in a while should still see laps for their last ride,
        # the same way every other last_* sensor reads it whenever it was.
        last_key = workouts[0].get("key") if workouts else None
        if last_key and last_key not in recent_keys:
            recent_keys.append(last_key)
        to_fetch = [k for k in recent_keys if k not in self._workout_hr_cache]
        if to_fetch:
            results = await asyncio.gather(
                *(self._client.async_get_workout_data(k) for k in to_fetch),
                return_exceptions=True,
            )
            # Only for the best-effort check below - keyed lookup back to each
            # raw workout's activity/start, built once rather than scanning
            # `workouts` again per key.
            workout_meta = {
                w["key"]: {
                    "activity_id": (activity_id := _as_int(w.get("activityId"))),
                    "activity": activity_name(activity_id),
                    "start_time": (
                        datetime.fromtimestamp(int(start) / 1000, tz=timezone.utc)
                        if (start := w.get("startTime"))
                        else None
                    ),
                }
                for w in workouts
                if w.get("key")
            }
            for key, result in zip(to_fetch, results):
                if isinstance(result, SuuntoAppAuthError):
                    raise result
                if isinstance(result, BaseException):
                    _LOGGER.debug("Workout data fetch failed (skipped): %s", result)
                    self.health.failed("workout_data", result, dt_util.utcnow())
                    continue
                self.health.ok("workout_data", dt_util.utcnow())
                samples: list[tuple[datetime, float]] = []
                for point in result.get("heartrates") or []:
                    epoch_ms = point.get("d")
                    bpm = _as_float(point.get("hr"))
                    if epoch_ms and bpm and bpm > 0:
                        samples.append(
                            (
                                datetime.fromtimestamp(
                                    int(epoch_ms) / 1000, tz=timezone.utc
                                ),
                                bpm,
                            )
                        )
                self._workout_hr_cache[key] = samples
                self._workout_laps_cache[key] = _normalize_laps(
                    result.get("eventlaps") or []
                )
                locations = result.get("locations") or []
                self._workout_route_cache[key] = _downsample_route(
                    _normalize_route(locations)
                )
                meta = workout_meta.get(key) or {}
                decoupling = patterns.aerobic_decoupling(
                    [
                        (t, bpm)
                        for point in result.get("heartrates") or []
                        if (t := _as_float(point.get("t"))) is not None
                        and (bpm := _as_float(point.get("hr")))
                    ],
                    [
                        (t, dist)
                        for row in locations
                        if (t := _as_float(row.get("t"))) is not None
                        and (dist := _as_float(row.get("s"))) is not None
                    ],
                )
                if decoupling is not None and meta.get("start_time"):
                    self._decoupling[key] = {
                        **decoupling,
                        "activity": meta.get("activity"),
                        "start_time": meta["start_time"],
                    }
                # Standard-distance PRs - foot activities only (same gating as
                # cadence_spm/stride_length), checked once per workout the
                # first time its /data is fetched. See self._best_efforts.
                if meta.get("activity_id") in FOOT_ACTIVITY_IDS:
                    for label, seconds in _best_efforts(locations).items():
                        current = self._best_efforts.get(label)
                        if current is None or seconds < current["value"]:
                            self._best_efforts[label] = {
                                "value": seconds,
                                "key": key,
                                "activity": meta.get("activity"),
                                "start_time": meta.get("start_time"),
                            }
        # Keep only the newest decoupling results (bound memory).
        newest = sorted(
            self._decoupling.items(), key=lambda kv: kv[1]["start_time"], reverse=True
        )[: patterns.DECOUPLING_HISTORY]
        self._decoupling = dict(newest)
        # Drop cached workouts that have aged out of the window (bound memory).
        self._workout_hr_cache = {
            k: v for k, v in self._workout_hr_cache.items() if k in recent_keys
        }
        self._workout_laps_cache = {
            k: v for k, v in self._workout_laps_cache.items() if k in recent_keys
        }
        self._workout_route_cache = {
            k: v for k, v in self._workout_route_cache.items() if k in recent_keys
        }
        for key in recent_keys:
            hr.extend(self._workout_hr_cache.get(key, []))

        # --- Daily series (one point per night/day) ---
        # Mean recovery balance per night-key (noon-to-noon), reusing the balance
        # samples already built above, to feed readiness for past nights the same
        # way the live sensor does for "today".
        bal_acc: dict[Any, list[float]] = defaultdict(list)
        for ts, pct in balance:
            bal_acc[(dt_util.as_local(ts) - timedelta(hours=12)).date()].append(pct)
        balance_by_night = {
            night_key: sum(vals) / len(vals) for night_key, vals in bal_acc.items()
        }

        sleep_dur: list[tuple[datetime, float]] = []
        sleep_hrv: list[tuple[datetime, float]] = []
        sleep_rhr: list[tuple[datetime, float]] = []
        sleep_quality: list[tuple[datetime, float]] = []
        sleep_spo2: list[tuple[datetime, float]] = []
        readiness: list[tuple[datetime, float]] = []
        for night_key, night in _group_sleep_nights(sleep).items():
            agg = _aggregate_night(night)
            ts = agg["timestamp"]
            if ts is None:
                continue
            for series, value in (
                (sleep_dur, agg["duration_hours"]),
                (sleep_hrv, agg["avg_hrv_ms"]),
                (sleep_rhr, agg["min_hr_bpm"]),
                (sleep_quality, agg["quality_pct"]),
                (sleep_spo2, agg["spo2_pct"]),
            ):
                if value is not None:
                    series.append((ts, value))
            score = metrics.readiness(
                latest_hrv=agg["avg_hrv_ms"],
                baseline_hrv=baseline_hrv,
                latest_rhr=agg["min_hr_bpm"],
                baseline_rhr=baseline_rhr,
                sleep_hours=agg["duration_hours"],
                balance_pct=balance_by_night.get(night_key),
            )
            if score is not None:
                readiness.append((ts, score))

        # Peak Training Effect / EPOC (one point per day, noon UTC). Suunto
        # computes both PER WORKOUT, not per day - on a day with more than one
        # session, the day's MAX is used (the hardest/most significant effort
        # of the day), matching how CTL/ATL/TSB below also collapse to one
        # point per day.
        pte_acc: dict[Any, list[float]] = defaultdict(list)
        epoc_acc: dict[Any, list[float]] = defaultdict(list)
        for w in workouts:
            start = w.get("startTime")
            if not start:
                continue
            day = dt_util.as_local(
                datetime.fromtimestamp(int(start) / 1000, tz=timezone.utc)
            ).date()
            summary = _extension(w, "SummaryExtension")
            pte_v = _as_float(summary.get("pte"))
            if pte_v is not None:
                pte_acc[day].append(pte_v)
            epoc_v = _as_float(summary.get("peakEpoc"))
            if epoc_v is not None:
                epoc_acc[day].append(epoc_v)
        pte_daily: list[tuple[datetime, float]] = [
            (datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc), round(max(values), 1))
            for day, values in pte_acc.items()
        ]
        epoc_daily: list[tuple[datetime, float]] = [
            (datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc), round(max(values), 1))
            for day, values in epoc_acc.items()
        ]

        # VO2max / estimated VO2max / fitness age trend (one point per day
        # that actually has a reading). Suunto only computes these from runs
        # and walks (see _fitness_snapshot), so most days contribute nothing -
        # that's fine, external statistics tolerate gaps, and the live
        # vo2max/estimated_vo2max/fitness_age sensors already hold the value
        # between readings. This just lets the same numbers be charted as a
        # trend instead of a single point-in-time state.
        vo2max_acc: dict[Any, list[float]] = defaultdict(list)
        estimated_vo2max_acc: dict[Any, list[float]] = defaultdict(list)
        fitness_age_acc: dict[Any, list[float]] = defaultdict(list)
        for w in workouts:
            start = w.get("startTime")
            if not start:
                continue
            day = dt_util.as_local(
                datetime.fromtimestamp(int(start) / 1000, tz=timezone.utc)
            ).date()
            for ext in _extensions(w, "FitnessExtension"):
                if (vo2 := _as_float(ext.get("vo2Max"))) is not None:
                    vo2max_acc[day].append(vo2)
                if (est := _as_float(ext.get("estimatedVo2Max"))) is not None:
                    estimated_vo2max_acc[day].append(est)
                if (age := _as_float(ext.get("fitnessAge"))) is not None:
                    fitness_age_acc[day].append(age)
        vo2max_daily: list[tuple[datetime, float]] = [
            (datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc), round(sum(values) / len(values), 1))
            for day, values in vo2max_acc.items()
        ]
        estimated_vo2max_daily: list[tuple[datetime, float]] = [
            (datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc), round(sum(values) / len(values), 1))
            for day, values in estimated_vo2max_acc.items()
        ]
        fitness_age_daily: list[tuple[datetime, float]] = [
            (datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc), round(sum(values) / len(values), 1))
            for day, values in fitness_age_acc.items()
        ]

        # CTL/ATL/TSB trend (one point per day), placed at noon UTC.
        ctl: list[tuple[datetime, float]] = []
        atl: list[tuple[datetime, float]] = []
        tsb: list[tuple[datetime, float]] = []
        for day, ctl_v, atl_v, tsb_v in metrics.training_load_series(daily_tss, today):
            when = datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc)
            ctl.append((when, ctl_v))
            atl.append((when, atl_v))
            tsb.append((when, tsb_v))

        await suunto_stats.async_update_statistics(
            self.hass,
            means=[
                ("hr", "Suunto HR (hourly)", "bpm", hr),
                ("recovery_balance", "Suunto recovery balance (hourly)", "%", balance),
                ("stress", "Suunto stress state (hourly)", None, stress),
                ("sleep_duration", "Suunto sleep duration", "h", sleep_dur),
                ("sleep_hrv", "Suunto sleep HRV", "ms", sleep_hrv),
                ("sleep_rhr", "Suunto sleep resting HR", "bpm", sleep_rhr),
                ("sleep_quality", "Suunto sleep quality", "%", sleep_quality),
                ("sleep_spo2", "Suunto sleep SpO2", "%", sleep_spo2),
                ("readiness", "Suunto readiness", None, readiness),
                ("fitness_ctl", "Suunto fitness (CTL)", None, ctl),
                ("fatigue_atl", "Suunto fatigue (ATL)", None, atl),
                ("form_tsb", "Suunto form (TSB)", None, tsb),
                ("pte", "Suunto peak training effect", None, pte_daily),
                ("epoc", "Suunto peak EPOC", "ml/kg", epoc_daily),
                ("vo2max", "Suunto VO2max", "ml/kg/min", vo2max_daily),
                ("estimated_vo2max", "Suunto estimated VO2max", "ml/kg/min", estimated_vo2max_daily),
                ("fitness_age", "Suunto fitness age", "years", fitness_age_daily),
            ],
            sums=[
                ("steps", "Suunto steps (hourly)", "steps", steps),
                ("energy", "Suunto energy (hourly)", "kcal", energy),
            ],
            sent=self._stats_sent,
        )

    async def _async_weekly_steps(self, now: datetime) -> int | None:
        """Total steps added to the ``suunto_app:steps`` statistic in the
        trailing 7 days.

        That statistic is a running cumulative sum (see statistics.py), so
        the total added in any window is just the difference between its
        value at the two ends - the same "look back a couple of days for the
        latest known sum" trick the sums importer itself uses to find its own
        continuation base. Returns None before the statistic has any data
        yet (e.g. right after a fresh install).
        """
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import (
            statistics_during_period,
        )

        statistic_id = f"{DOMAIN}:steps"

        async def _sum_at(at: datetime) -> float | None:
            rows = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass,
                at - timedelta(days=2),
                at,
                {statistic_id},
                "hour",
                None,
                {"sum"},
            )
            series = rows.get(statistic_id) if rows else None
            if series and series[-1].get("sum") is not None:
                return float(series[-1]["sum"])
            return None

        current = await _sum_at(now)
        if current is None:
            return None
        baseline = await _sum_at(now - timedelta(days=7))
        return round(current - (baseline or 0))
