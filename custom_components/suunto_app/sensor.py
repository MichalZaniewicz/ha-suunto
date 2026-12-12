"""Sensor platform for the Suunto App (unofficial) integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, UnitOfLength, UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)
from homeassistant.util import dt as dt_util

from . import SuuntoAppConfigEntry, suunto_device_info
from .ai_insight import MAX_STATE_LENGTH, SuuntoAiInsight
from .ai_weekly import SuuntoAiWeekly
from .calendar_feed import feed_url
from .const import (
    CONF_CALENDAR_FEED_ENABLED,
    CONF_CALENDAR_FEED_TOKEN,
    CONF_GEAR,
    DEFAULT_CALENDAR_FEED_ENABLED,
    DOMAIN,
)
from .coordinator import is_last_night

UNIT_BPM = "bpm"
UNIT_KCAL = "kcal"
UNIT_STEPS = "steps"
UNIT_MS = "ms"
UNIT_WORKOUTS = "workouts"
UNIT_LAPS = "laps"
UNIT_VO2MAX = "ml/kg/min"
UNIT_YEARS = "years"
UNIT_KCAL_PER_DAY = "kcal/d"

# Decimal places to display per sensor (HA rounds state, history and tooltips).
# Without this, rounded floats show artifacts like -11.199999999999998.
_DISPLAY_PRECISION: dict[str, int] = {
    # whole numbers
    "current_hr": 0, "daily_steps": 0, "daily_energy": 0, "daily_total_energy": 0, "bmr": 0, "sleep_deep": 0,
    "nap_duration": 0,
    "sleep_avg_hr": 0, "sleep_min_hr": 0, "last_avg_hr": 0, "last_max_hr": 0,
    "last_distance": 0, "last_duration": 0, "last_pct_hrmax": 0, "last_cadence": 0,
    "last_ascent": 0, "last_ascent_rate": 0, "last_cal_per_km": 0, "resting_hr": 0,
    "last_descent": 0, "last_ascent_time": 0, "last_descent_time": 0,
    "last_min_altitude": 0, "last_max_altitude": 0,
    "stress_state": 0, "stress_today": 0, "workouts_7d": 0, "workouts_30d": 0, "lifetime_workouts": 0,
    "lifetime_days": 0, "lifetime_energy": 0, "readiness": 0, "fitness_age": 0,
    "last_feeling": 0, "days_since_last_workout": 0, "training_records": 0,
    "training_records_month": 0, "training_records_year": 0,
    "year_workouts": 0, "year_active_days": 0, "year_energy": 0,
    "month_workouts": 0, "month_active_days": 0, "month_energy": 0,
    "best_efforts": 0, "weekly_steps": 0, "current_streak": 0,
    "sleep_regularity": 0, "social_jetlag": 0,
    # one decimal
    "sleep_duration": 1, "sleep_quality": 1, "sleep_spo2": 1, "sleep_hrv": 1,
    "recovery_balance": 1, "recovery_time": 1, "hrv_baseline": 1,
    "resting_hr_baseline": 1, "fitness_ctl": 1, "fatigue_atl": 1, "form_tsb": 1,
    "vo2max": 1, "estimated_vo2max": 1, "last_pte": 1, "last_epoc": 1,
    "last_avg_speed": 1, "last_tss": 1, "last_stride": 1, "last_zone0": 1,
    "last_zone1": 1, "last_zone2": 1, "last_zone3": 1, "last_zone4": 1, "last_zone5": 1,
    "weekly_distance": 1, "weekly_time": 1, "lifetime_distance": 1, "lifetime_time": 1,
    "last_workout_weather": 1, "year_distance": 1, "year_time": 1,
    "month_distance": 1, "month_time": 1, "aerobic_decoupling": 1,
    # two decimals
    "acwr": 2, "last_avg_pace": 2,
}

# Which coordinator feeds a sensor: "fast" (live activity) or "daily" (history).
SOURCE_FAST = "fast"
SOURCE_DAILY = "daily"


def _section(section: str, field: str) -> Callable[[dict[str, Any]], Any]:
    """Build a value_fn that reads ``field`` from a coordinator data section."""
    return lambda data: (data.get(section) or {}).get(field)


def _workout_location_state(data: dict[str, Any]) -> str | None:
    """Human-readable "lat, lon" for the last workout's start, or None."""
    workout = data.get("workout") or {}
    lat, lon = workout.get("start_lat"), workout.get("start_lon")
    if lat is None or lon is None:
        return None
    return f"{lat}, {lon}"


def _workout_location_attrs(data: dict[str, Any]) -> dict[str, Any] | None:
    """Expose latitude/longitude so the entity plots on a Map card, plus the
    full route as a ``[[lat, lon, speed_kmh], ...]`` list for a custom route
    card - each vertex carries its own speed so the card can color the track
    by pace without a second data source.

    ``route`` is in ``SuuntoAppSensor._unrecorded_attributes`` - a GPS track
    is only useful to a dashboard
    reading the live state, never worth keeping in the recorder's history on
    every hourly update.
    """
    workout = data.get("workout") or {}
    lat, lon = workout.get("start_lat"), workout.get("start_lon")
    if lat is None or lon is None:
        return None
    attrs: dict[str, Any] = {"latitude": lat, "longitude": lon}
    if route := workout.get("route"):
        attrs["route"] = route
    return attrs


def _zone_attrs(number: int) -> Callable[[dict[str, Any]], dict[str, Any] | None]:
    """Build an attributes_fn exposing zone ``number``'s bpm bounds.

    The state is how long the last workout spent in the zone; these turn that
    into something readable ("38 min at 133-152 bpm"). Absent on workouts whose
    record carries no ``IntensityExtension`` thresholds.

    Only the bounds that are actually known are exposed: zone 1 has no lower
    limit of its own upstream, so it gets an upper bound alone rather than a
    made-up floor.
    """

    def attrs(data: dict[str, Any]) -> dict[str, Any] | None:
        limits = ((data.get("workout") or {}).get("hr_zone_limits") or {}).get(number)
        if not limits:
            return None
        known = {
            "lower_limit_bpm": limits.get("lower_bpm"),
            "upper_limit_bpm": limits.get("upper_bpm"),
        }
        return {key: value for key, value in known.items() if value is not None} or None

    return attrs


def _laps_count(data: dict[str, Any]) -> int | None:
    """State = number of laps in the last workout, or None if we have no workout at all yet."""
    workout = data.get("workout")
    if workout is None:
        return None
    return len(workout.get("laps") or [])


def _laps_attrs(data: dict[str, Any]) -> dict[str, Any] | None:
    """Per-lap time/distance/pace, the same shape as the recent-workouts list."""
    laps = (data.get("workout") or {}).get("laps")
    return {"laps": laps} if laps else None


def _tags_state(data: dict[str, Any]) -> str | None:
    """Readable label for the last workout's first Suunto tag.

    Suunto classifies a session itself (``COMMUTE``, ``IMPACT_STRENGTH``,
    ``IMPACT_LONG_AEROBIC_BASE``, ...). The raw vocabulary is SHOUTED, so the
    state is title-cased for the UI while the untouched list rides in the
    ``tags`` attribute for automations to match on.
    """
    tags = (data.get("workout") or {}).get("tags") or []
    if not tags:
        return None
    return tags[0].replace("_", " ").capitalize()


def _nap_attrs(data: dict[str, Any]) -> dict[str, Any] | None:
    """Show the nap count and the day it was recorded.

    Naps are far less regular than night sleep, so the state can be several
    days old - surface the date instead of letting it look like today's nap.
    """
    nap = data.get("nap") or {}
    date = nap.get("date")
    if date is None:
        return None
    return {"nap_count": nap.get("segments"), "date": date.isoformat()}


def _weather_attrs(data: dict[str, Any]) -> dict[str, Any] | None:
    """Humidity/wind/condition alongside the last workout's temperature state.

    Only present on outdoor workouts (WeatherExtension is absent indoors).
    """
    workout = data.get("workout") or {}
    known = {
        "humidity_pct": workout.get("weather_humidity_pct"),
        "wind_speed_kmh": workout.get("weather_wind_kmh"),
        "wind_direction_deg": workout.get("weather_wind_deg"),
        "condition": workout.get("weather_condition"),
    }
    return {k: v for k, v in known.items() if v is not None} or None


def _achievements_attrs(data: dict[str, Any]) -> dict[str, Any] | None:
    """The last workout's raw achievements list plus its route ranking."""
    workout = data.get("workout") or {}
    known = {
        "achievements": workout.get("achievements") or None,
        "route_ranking": workout.get("route_ranking"),
    }
    return {k: v for k, v in known.items() if v is not None} or None


def _fitness_attrs(data: dict[str, Any]) -> dict[str, Any] | None:
    """Show when (and from which workout) the fitness reading came.

    Suunto only computes VO2max from runs and walks, so on a cycling-heavy
    account the value can be weeks old - surface that instead of letting it look
    like today's measurement.
    """
    fitness = data.get("fitness") or {}
    measured_at = fitness.get("measured_at")
    if measured_at is None:
        return None
    return {
        "measured_at": measured_at.isoformat(),
        "measured_from": fitness.get("activity"),
    }


def _pr_dict(
    entry: dict[str, Any] | None, *, divisor: float = 1, round_to: int = 0
) -> dict[str, Any] | None:
    """Reshape one coordinator PR entry (``{value, key, start_time, activity}``)
    for display: convert the raw unit (meters, minutes, ...) and drop the
    internal workout ``key``.
    """
    if not entry or entry.get("value") is None:
        return None
    start = entry.get("start_time")
    return {
        "value": round(entry["value"] / divisor, round_to),
        "activity": entry.get("activity"),
        "start_time": start.isoformat() if start else None,
    }


def _records_attrs_for(section: str) -> Callable[[dict[str, Any]], dict[str, Any] | None]:
    """Build an attributes_fn reading a personal-records snapshot from ``section``.

    Shared by the all-time (``records``) and calendar-month (``records_month``)
    sensors - same PR shape either way, just a different window behind it.
    """

    def _attrs(data: dict[str, Any]) -> dict[str, Any] | None:
        records = data.get(section) or {}
        out = {
            "fastest_pace_min_km": _pr_dict(records.get("fastest_pace"), round_to=2),
            "biggest_climb_m": _pr_dict(records.get("biggest_climb")),
            "longest_workout_min": _pr_dict(records.get("longest_workout")),
            "farthest_workout_km": _pr_dict(
                records.get("farthest_workout"), divisor=1000, round_to=1
            ),
            "hardest_workout_tss": _pr_dict(records.get("hardest_workout"), round_to=1),
        }
        return {k: v for k, v in out.items() if v is not None} or None

    return _attrs


# All-time personal records - fastest pace, biggest climb, longest and farthest
# single workout, highest single-session TSS - each with the workout it
# happened in. Seeded by a deep history scan, then held and stored
# (coordinator._async_deep_scan / _merge_records), so these are true
# lifetime bests, not bounded to the normal 90-day fetch window.
_records_attrs = _records_attrs_for("records")

# Same PR shape, but scoped to the current calendar month and recomputed fresh
# every cycle (coordinator._workouts_since) - no seeding, it resets itself.
_records_month_attrs = _records_attrs_for("records_month")

# Same PR shape, scoped to the current calendar year. Unlike the month version,
# this DOES need the deep scan (a year doesn't fit inside the normal
# 90-day window) - see coordinator._async_deep_scan - and resets on
# every New Year's rollover instead of the 1st of each month.
_records_year_attrs = _records_attrs_for("records_year")


def _best_effort_attrs(data: dict[str, Any]) -> dict[str, Any] | None:
    """Per-standard-distance PR times (seconds), each with the workout it
    happened in - see coordinator._best_efforts / STANDARD_DISTANCES_M.
    Tracked going forward only (no deep scan - a best effort needs a
    per-workout /data fetch, unlike the other PR sensors above), so a fresh
    install/update starts with nothing here and fills in as new runs sync.
    """
    efforts = data.get("best_efforts") or {}
    out = {
        f"{label}_seconds": pr
        for label in ("1k", "5k", "10k", "half_marathon", "marathon")
        if (pr := _pr_dict(efforts.get(label), round_to=1)) is not None
    }
    return out or None


def _tags_attrs(data: dict[str, Any]) -> dict[str, Any] | None:
    """Suunto's raw classification tags, plus whether this workout was typed
    in manually rather than synced from the watch (see
    coordinator._normalize_workout's ``is_manually_added``).
    """
    workout = data.get("workout") or {}
    out: dict[str, Any] = {}
    if tags := workout.get("tags"):
        out["tags"] = tags
    if (manual := workout.get("is_manually_added")) is not None:
        out["is_manually_added"] = manual
    return out or None


def _tss_attrs(data: dict[str, Any]) -> dict[str, Any] | None:
    """MET-based TSS alongside the sensor's own HR-based state, when known.

    See coordinator._tss_met - the exact ``tssList`` item shape was never
    confirmed live, so this rides as an optional attribute rather than a
    guaranteed field. ``has_hr`` false means the state itself is MET-based
    too (Suunto's fallback on a workout recorded without heart rate).
    """
    workout = data.get("workout") or {}
    out: dict[str, Any] = {}
    if (tss_met := workout.get("tss_met")) is not None:
        out["tss_met"] = tss_met
    if (has_hr := workout.get("has_hr")) is not None:
        out["has_hr"] = has_hr
    return out or None


def _stress_state_attrs(data: dict[str, Any]) -> dict[str, Any] | None:
    """The stress state's name (recovering / active / inactive / stressed)."""
    name = (data.get("recovery") or {}).get("stress_name")
    return {"state_name": name} if name else None


def _stress_today_attrs(data: dict[str, Any]) -> dict[str, Any] | None:
    """Today's minutes per stress state, plus yesterday's complete day."""
    stress = data.get("stress") or {}
    today = stress.get("today")
    if not today and not stress.get("yesterday"):
        return None
    attrs: dict[str, Any] = dict(today or {})
    if yesterday := stress.get("yesterday"):
        attrs["yesterday"] = yesterday
    return attrs


def _recovery_attrs(data: dict[str, Any]) -> dict[str, Any] | None:
    """Whether the last workout had heart rate, and Suunto's own recovery time
    when it was replaced (see coordinator._recovery_seconds).
    """
    workout = data.get("workout") or {}
    out: dict[str, Any] = {}
    if (has_hr := workout.get("has_hr")) is not None:
        out["has_hr"] = has_hr
    if (reported := workout.get("reported_recovery_time_hours")) is not None:
        out["reported_recovery_time_hours"] = reported
    return out or None


def _sleep_attrs(data: dict[str, Any]) -> dict[str, Any] | None:
    """The night the sleep sensors describe, and whether it is not last night
    (coordinator.is_last_night) - a missing night otherwise looks exactly
    like the previous one.
    """
    sleep = data.get("sleep") or {}
    night = sleep.get("night")
    if night is None:
        return None
    return {"night": night.isoformat(), "stale": not is_last_night(night, dt_util.now())}


def _commute_attrs_for(period: str) -> Callable[[dict[str, Any]], dict[str, Any] | None]:
    """Rides, days, average duration and the fuel/money/CO2 saved for one
    commute window ("month" or "year") - see coordinator._commute_snapshot.
    The sensor's own state is the distance.
    """

    def _attrs(data: dict[str, Any]) -> dict[str, Any] | None:
        commute = (data.get("commute") or {}).get(period)
        if not commute:
            return None
        return {key: value for key, value in commute.items() if key != "distance_km"}

    return _attrs


def _forecast_attrs(data: dict[str, Any]) -> dict[str, Any] | None:
    """When form peaks if you rest from today, how high, the weekly load that
    holds fitness steady, and the day-by-day projection for a chart card.
    """
    forecast = data.get("forecast")
    if not forecast:
        return None
    return {key: value for key, value in forecast.items() if key != "tomorrow_tsb"}


def _goal_attrs_for(goal_key: str) -> Callable[[dict[str, Any]], dict[str, Any] | None]:
    """The target the user set in the Suunto app for this metric, as a `goal`
    attribute (see coordinator._profile_goals) - so a goal card can follow the
    app instead of a number typed into the card.
    """

    def _attrs(data: dict[str, Any]) -> dict[str, Any] | None:
        goal = (data.get("goals") or {}).get(goal_key)
        return {"goal": goal} if goal is not None else None

    return _attrs


def _bmr_attrs(data: dict[str, Any]) -> dict[str, Any] | None:
    """The profile inputs behind the BMR, so a wrong value can be traced to a
    wrong weight/height/birthdate in the Suunto app rather than guessed at.
    """
    profile = data.get("profile") or {}
    if profile.get("bmr_kcal") is None:
        return None
    goals = data.get("goals") or {}
    return {
        # Weekly training-time and sleep targets from the same profile; the
        # step and calorie targets ride on their own sensors as `goal`.
        "goal_weekly_training_hours": goals.get("weekly_training_hours"),
        "goal_sleep_hours": goals.get("sleep_hours"),
        "formula": "Mifflin-St Jeor",
        "weight_kg": profile.get("weight_kg"),
        "height_cm": profile.get("height_cm"),
        "age": profile.get("age"),
    }


def _current_hr_attrs(data: dict[str, Any]) -> dict[str, Any] | None:
    """When the shown heart rate was measured - not always the newest 10-min
    record, see coordinator._current_hr.
    """
    at = (data.get("activity") or {}).get("current_hr_at")
    return {"measured_at": at.isoformat()} if at is not None else None


def _readiness_attrs(data: dict[str, Any]) -> dict[str, Any] | None:
    """The sleep night readiness would use, and whether it was left out as stale."""
    baseline = data.get("baseline") or {}
    night = baseline.get("sleep_night")
    if night is None:
        return None
    return {"sleep_night": night.isoformat(), "sleep_stale": baseline.get("sleep_stale")}


def _cadence_attrs(data: dict[str, Any]) -> dict[str, Any] | None:
    """Steps/min equivalent of the last workout's cadence, foot-based activities
    only. The sensor's own state/unit deliberately stays rpm/cycle-rate for
    every sport (see coordinator._normalize_workout) so history is never
    rewritten - this rides alongside it as an attribute instead.
    """
    spm = (data.get("workout") or {}).get("cadence_spm")
    return {"cadence_spm": spm} if spm is not None else None


def _attrs_except(section: str, *skip: str) -> Callable[[dict[str, Any]], dict[str, Any] | None]:
    """Build an attributes_fn exposing a data section minus the state field(s)."""

    def _attrs(data: dict[str, Any]) -> dict[str, Any] | None:
        values = data.get(section)
        if not values:
            return None
        return {key: value for key, value in values.items() if key not in skip}

    return _attrs


def _decoupling_attrs(data: dict[str, Any]) -> dict[str, Any] | None:
    """The latest eligible workout's halves, plus a short per-workout trend."""
    decoupling = data.get("decoupling")
    if not decoupling:
        return None
    attrs = {
        key: value
        for key, value in decoupling.items()
        if key not in ("decoupling_pct", "history")
    }
    attrs["history"] = [
        {
            "start_time": item["start_time"],
            "activity": item.get("activity"),
            "decoupling_pct": item["decoupling_pct"],
        }
        for item in decoupling.get("history") or []
    ]
    return attrs


def _insights_state(data: dict[str, Any]) -> str | None:
    """The strongest personal pattern as one sentence, or None."""
    insights = (data.get("insights") or {}).get("insights") or []
    return insights[0]["text"][:MAX_STATE_LENGTH] if insights else None


@dataclass(frozen=True, kw_only=True)
class SuuntoAppSensorDescription(SensorEntityDescription):
    """Describes a Suunto App sensor and how to compute its value."""

    value_fn: Callable[[dict[str, Any]], Any]
    source: str = SOURCE_DAILY
    attributes_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None


SENSORS: tuple[SuuntoAppSensorDescription, ...] = (
    # --- Sleep ---
    SuuntoAppSensorDescription(
        key="sleep_duration",
        translation_key="sleep_duration",
        native_unit_of_measurement=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("sleep", "duration_hours"),
        attributes_fn=_sleep_attrs,
    ),
    SuuntoAppSensorDescription(
        key="sleep_deep",
        translation_key="sleep_deep",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("sleep", "deep_minutes"),
    ),
    SuuntoAppSensorDescription(
        key="sleep_light",
        translation_key="sleep_light",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("sleep", "light_minutes"),
    ),
    SuuntoAppSensorDescription(
        key="sleep_rem",
        translation_key="sleep_rem",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("sleep", "rem_minutes"),
    ),
    SuuntoAppSensorDescription(
        key="sleep_avg_hr",
        translation_key="sleep_avg_hr",
        native_unit_of_measurement=UNIT_BPM,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("sleep", "avg_hr_bpm"),
    ),
    SuuntoAppSensorDescription(
        key="sleep_min_hr",
        translation_key="sleep_min_hr",
        native_unit_of_measurement=UNIT_BPM,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("sleep", "min_hr_bpm"),
    ),
    SuuntoAppSensorDescription(
        key="sleep_quality",
        translation_key="sleep_quality",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("sleep", "quality_pct"),
    ),
    SuuntoAppSensorDescription(
        key="sleep_spo2",
        translation_key="sleep_spo2",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("sleep", "spo2_pct"),
    ),
    SuuntoAppSensorDescription(
        key="sleep_hrv",
        translation_key="sleep_hrv",
        native_unit_of_measurement=UNIT_MS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("sleep", "avg_hrv_ms"),
    ),
    SuuntoAppSensorDescription(
        key="sleep_time",
        translation_key="sleep_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_section("sleep", "timestamp"),
    ),
    SuuntoAppSensorDescription(
        key="wake_time",
        translation_key="wake_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_section("sleep", "wake_time"),
    ),
    SuuntoAppSensorDescription(
        key="nap_duration",
        translation_key="nap_duration",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("nap", "duration_minutes"),
        attributes_fn=_nap_attrs,
    ),
    # --- Recovery ---
    SuuntoAppSensorDescription(
        key="recovery_balance",
        translation_key="recovery_balance",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("recovery", "balance_pct"),
    ),
    SuuntoAppSensorDescription(
        key="stress_state",
        translation_key="stress_state",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("recovery", "stress_state"),
        attributes_fn=_stress_state_attrs,
    ),
    SuuntoAppSensorDescription(
        key="stress_today",
        translation_key="stress_today",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: ((d.get("stress") or {}).get("today") or {}).get("stressed_minutes"),
        attributes_fn=_stress_today_attrs,
    ),
    SuuntoAppSensorDescription(
        key="last_sync",
        translation_key="last_sync",
        device_class=SensorDeviceClass.TIMESTAMP,
        # About the watch link, not the athlete: the device page's
        # Diagnostic section, left out of auto-generated dashboards.
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_section("sync", "last_sync"),
        attributes_fn=_attrs_except("sync", "last_sync"),
    ),
    # --- Daily activity ---
    SuuntoAppSensorDescription(
        key="daily_steps",
        translation_key="daily_steps",
        native_unit_of_measurement=UNIT_STEPS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        source=SOURCE_FAST,
        value_fn=_section("activity", "daily_steps"),
        attributes_fn=_goal_attrs_for("daily_steps"),
    ),
    SuuntoAppSensorDescription(
        key="daily_energy",
        translation_key="daily_energy",
        native_unit_of_measurement=UNIT_KCAL,
        state_class=SensorStateClass.TOTAL_INCREASING,
        source=SOURCE_FAST,
        value_fn=_section("activity", "daily_energy_kcal"),
        attributes_fn=_goal_attrs_for("daily_energy_kcal"),
    ),
    # Active energy plus BMR accrued so far today - the app's "calories" figure.
    SuuntoAppSensorDescription(
        key="daily_total_energy",
        translation_key="daily_total_energy",
        native_unit_of_measurement=UNIT_KCAL,
        state_class=SensorStateClass.TOTAL_INCREASING,
        source=SOURCE_FAST,
        value_fn=_section("activity", "daily_total_energy_kcal"),
    ),
    SuuntoAppSensorDescription(
        key="bmr",
        translation_key="bmr",
        native_unit_of_measurement=UNIT_KCAL_PER_DAY,
        state_class=SensorStateClass.MEASUREMENT,
        source=SOURCE_FAST,
        value_fn=_section("profile", "bmr_kcal"),
        attributes_fn=_bmr_attrs,
    ),
    SuuntoAppSensorDescription(
        key="current_hr",
        translation_key="current_hr",
        native_unit_of_measurement=UNIT_BPM,
        state_class=SensorStateClass.MEASUREMENT,
        source=SOURCE_FAST,
        value_fn=_section("activity", "current_hr_bpm"),
        attributes_fn=_current_hr_attrs,
    ),
    # --- Last workout ---
    SuuntoAppSensorDescription(
        key="last_activity",
        translation_key="last_activity",
        value_fn=_section("workout", "activity"),
    ),
    SuuntoAppSensorDescription(
        key="last_workout_start",
        translation_key="last_workout_start",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_section("workout", "start_time"),
    ),
    SuuntoAppSensorDescription(
        key="days_since_last_workout",
        translation_key="days_since_last_workout",
        native_unit_of_measurement=UnitOfTime.DAYS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "days_since"),
    ),
    # Start position of the last workout. The latitude/longitude attributes let
    # the entity be plotted directly on a Map card; state is a "lat, lon" string
    # (unknown for indoor workouts with no GPS track).
    SuuntoAppSensorDescription(
        key="last_workout_location",
        translation_key="last_workout_location",
        value_fn=_workout_location_state,
        attributes_fn=_workout_location_attrs,
    ),
    SuuntoAppSensorDescription(
        key="last_distance",
        translation_key="last_distance",
        native_unit_of_measurement=UnitOfLength.METERS,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "distance_meters"),
    ),
    SuuntoAppSensorDescription(
        key="last_duration",
        translation_key="last_duration",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "duration_minutes"),
    ),
    SuuntoAppSensorDescription(
        key="last_ascent",
        translation_key="last_ascent",
        native_unit_of_measurement=UnitOfLength.METERS,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "ascent_meters"),
    ),
    SuuntoAppSensorDescription(
        key="last_descent",
        translation_key="last_descent",
        native_unit_of_measurement=UnitOfLength.METERS,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "descent_meters"),
    ),
    SuuntoAppSensorDescription(
        key="last_ascent_time",
        translation_key="last_ascent_time",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "ascent_time_minutes"),
    ),
    SuuntoAppSensorDescription(
        key="last_descent_time",
        translation_key="last_descent_time",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "descent_time_minutes"),
    ),
    SuuntoAppSensorDescription(
        key="last_min_altitude",
        translation_key="last_min_altitude",
        native_unit_of_measurement=UnitOfLength.METERS,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "min_altitude_meters"),
    ),
    SuuntoAppSensorDescription(
        key="last_max_altitude",
        translation_key="last_max_altitude",
        native_unit_of_measurement=UnitOfLength.METERS,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "max_altitude_meters"),
    ),
    # Peak Training Effect: Suunto's own 1..5 rating of the session's impact.
    SuuntoAppSensorDescription(
        key="last_pte",
        translation_key="last_pte",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "pte"),
    ),
    # Peak EPOC - the oxygen debt the session built up; PTE is derived from it.
    SuuntoAppSensorDescription(
        key="last_epoc",
        translation_key="last_epoc",
        native_unit_of_measurement="ml/kg",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "epoc"),
    ),
    # The user's own 1..5 rating, only present when they rated it on the watch.
    SuuntoAppSensorDescription(
        key="last_feeling",
        translation_key="last_feeling",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "feeling"),
    ),
    # Suunto's own classification; the full raw list rides in the attributes.
    SuuntoAppSensorDescription(
        key="last_workout_tags",
        translation_key="last_workout_tags",
        value_fn=_tags_state,
        attributes_fn=_tags_attrs,
    ),
    # On-site temperature at the last workout; humidity/wind/condition ride in
    # attributes. Outdoor workouts only - unknown on an indoor session.
    SuuntoAppSensorDescription(
        key="last_workout_weather",
        translation_key="last_workout_weather",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "weather_temp_c"),
        attributes_fn=_weather_attrs,
    ),
    # Route achievements ("Fastest time on this route", ...); state is the count
    # (0 on most workouts - only 48 of 491 carried one in the live probe).
    SuuntoAppSensorDescription(
        key="last_workout_achievements",
        translation_key="last_workout_achievements",
        value_fn=lambda d: len((d.get("workout") or {}).get("achievements") or []),
        attributes_fn=_achievements_attrs,
    ),
    SuuntoAppSensorDescription(
        key="recovery_time",
        translation_key="recovery_time",
        native_unit_of_measurement=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "recovery_time_hours"),
        attributes_fn=_recovery_attrs,
    ),
    # When Suunto's recovery countdown from the last workout finishes.
    SuuntoAppSensorDescription(
        key="recovery_until",
        translation_key="recovery_until",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_section("workout", "recovered_at"),
        attributes_fn=_recovery_attrs,
    ),
    SuuntoAppSensorDescription(
        key="last_avg_hr",
        translation_key="last_avg_hr",
        native_unit_of_measurement=UNIT_BPM,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "avg_hr_bpm"),
    ),
    SuuntoAppSensorDescription(
        key="last_max_hr",
        translation_key="last_max_hr",
        native_unit_of_measurement=UNIT_BPM,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "max_hr_bpm"),
    ),
    SuuntoAppSensorDescription(
        key="last_avg_speed",
        translation_key="last_avg_speed",
        native_unit_of_measurement="km/h",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "avg_speed_kmh"),
    ),
    SuuntoAppSensorDescription(
        key="last_avg_pace",
        translation_key="last_avg_pace",
        native_unit_of_measurement="min/km",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "avg_pace_min_km"),
    ),
    SuuntoAppSensorDescription(
        key="last_cadence",
        translation_key="last_cadence",
        native_unit_of_measurement="rpm",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "cadence"),
        attributes_fn=_cadence_attrs,
    ),
    SuuntoAppSensorDescription(
        key="last_tss",
        translation_key="last_tss",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "tss"),
        attributes_fn=_tss_attrs,
    ),
    SuuntoAppSensorDescription(
        key="last_zone0",
        translation_key="last_zone0",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "zone0_min"),
        attributes_fn=_zone_attrs(0),
    ),
    SuuntoAppSensorDescription(
        key="last_zone1",
        translation_key="last_zone1",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "zone1_min"),
        attributes_fn=_zone_attrs(1),
    ),
    SuuntoAppSensorDescription(
        key="last_zone2",
        translation_key="last_zone2",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "zone2_min"),
        attributes_fn=_zone_attrs(2),
    ),
    SuuntoAppSensorDescription(
        key="last_zone3",
        translation_key="last_zone3",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "zone3_min"),
        attributes_fn=_zone_attrs(3),
    ),
    SuuntoAppSensorDescription(
        key="last_zone4",
        translation_key="last_zone4",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "zone4_min"),
        attributes_fn=_zone_attrs(4),
    ),
    SuuntoAppSensorDescription(
        key="last_zone5",
        translation_key="last_zone5",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "zone5_min"),
        attributes_fn=_zone_attrs(5),
    ),
    SuuntoAppSensorDescription(
        key="last_workout_laps",
        translation_key="last_workout_laps",
        native_unit_of_measurement=UNIT_LAPS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_laps_count,
        attributes_fn=_laps_attrs,
    ),
    # --- Lifetime stats ---
    SuuntoAppSensorDescription(
        key="lifetime_distance",
        translation_key="lifetime_distance",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=_section("stats", "distance_km"),
    ),
    SuuntoAppSensorDescription(
        key="lifetime_time",
        translation_key="lifetime_time",
        native_unit_of_measurement=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=_section("stats", "time_hours"),
    ),
    SuuntoAppSensorDescription(
        key="lifetime_energy",
        translation_key="lifetime_energy",
        native_unit_of_measurement=UNIT_KCAL,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=_section("stats", "energy_kcal"),
    ),
    SuuntoAppSensorDescription(
        key="lifetime_workouts",
        translation_key="lifetime_workouts",
        native_unit_of_measurement=UNIT_WORKOUTS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=_section("stats", "workouts"),
    ),
    SuuntoAppSensorDescription(
        key="lifetime_days",
        translation_key="lifetime_days",
        native_unit_of_measurement="d",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=_section("stats", "active_days"),
    ),
    # Lifetime totals split per sport - state is the number of activity types,
    # the breakdown (distance/time/count/energy per sport) rides in attributes.
    SuuntoAppSensorDescription(
        key="lifetime_by_activity",
        translation_key="lifetime_by_activity",
        value_fn=lambda d: len((d.get("stats") or {}).get("by_activity") or []),
        # The sports' colours ride here too, for the cards: sport_palette is
        # each sport's slot 1-12 (kept for good), sport_colors your own ones
        # from Configure, sport_colors_unmatched the lines that matched nothing.
        attributes_fn=lambda d: {
            "activities": (d.get("stats") or {}).get("by_activity") or [],
            "sport_palette": (d.get("sports") or {}).get("palette") or {},
            "sport_colors": (d.get("sports") or {}).get("colors") or {},
            "sport_colors_unmatched": (d.get("sports") or {}).get("unmatched") or [],
        },
    ),
    # --- This year's totals (a "year in review" snapshot) ---
    # Same shape as the lifetime stats above, scoped to the current calendar
    # year - resets on Jan 1, see coordinator._period_totals_snapshot /
    # _async_deep_scan. Unknown until that scan has succeeded, never a
    # 90-day undercount (a drop would read as a meter reset). TOTAL_INCREASING is still correct here (like
    # daily_steps/daily_energy): HA reads the Jan 1 drop as a legitimate meter
    # reset, not a bad reading, same as any other periodically-resetting total.
    SuuntoAppSensorDescription(
        key="year_distance",
        translation_key="year_distance",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=_section("year_totals", "distance_km"),
    ),
    SuuntoAppSensorDescription(
        key="year_time",
        translation_key="year_time",
        native_unit_of_measurement=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=_section("year_totals", "time_hours"),
    ),
    SuuntoAppSensorDescription(
        key="year_energy",
        translation_key="year_energy",
        native_unit_of_measurement=UNIT_KCAL,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=_section("year_totals", "energy_kcal"),
    ),
    # State is workout count; the year's single most-common activity rides in
    # attributes (e.g. "Cycling, 62% of this year's workouts") - same pattern
    # as putting secondary narrative info alongside the stat it's most tied
    # to, rather than a 6th sensor just for "main activity".
    SuuntoAppSensorDescription(
        key="year_workouts",
        translation_key="year_workouts",
        native_unit_of_measurement=UNIT_WORKOUTS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=_section("year_totals", "workouts"),
        attributes_fn=lambda d: (
            {
                "main_activity": totals.get("main_activity"),
                "main_activity_workouts": totals.get("main_activity_workouts"),
                "main_activity_pct": totals.get("main_activity_pct"),
            }
            if (totals := d.get("year_totals") or {}).get("main_activity")
            else None
        ),
    ),
    SuuntoAppSensorDescription(
        key="year_active_days",
        translation_key="year_active_days",
        native_unit_of_measurement="d",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=_section("year_totals", "active_days"),
    ),
    # --- This month's totals (same idea as "this year" above, shorter window) ---
    SuuntoAppSensorDescription(
        key="month_distance",
        translation_key="month_distance",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=_section("month_totals", "distance_km"),
    ),
    SuuntoAppSensorDescription(
        key="month_time",
        translation_key="month_time",
        native_unit_of_measurement=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=_section("month_totals", "time_hours"),
    ),
    SuuntoAppSensorDescription(
        key="month_energy",
        translation_key="month_energy",
        native_unit_of_measurement=UNIT_KCAL,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=_section("month_totals", "energy_kcal"),
    ),
    SuuntoAppSensorDescription(
        key="month_workouts",
        translation_key="month_workouts",
        native_unit_of_measurement=UNIT_WORKOUTS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=_section("month_totals", "workouts"),
        attributes_fn=lambda d: (
            {
                "main_activity": totals.get("main_activity"),
                "main_activity_workouts": totals.get("main_activity_workouts"),
                "main_activity_pct": totals.get("main_activity_pct"),
            }
            if (totals := d.get("month_totals") or {}).get("main_activity")
            else None
        ),
    ),
    SuuntoAppSensorDescription(
        key="month_active_days",
        translation_key="month_active_days",
        native_unit_of_measurement="d",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=_section("month_totals", "active_days"),
    ),
    # All-time personal records - state is the longest streak (days); the
    # individual PRs (fastest pace, biggest climb, longest/farthest/hardest
    # single workout) ride in attributes, each with the workout it happened
    # in. See coordinator._async_deep_scan for how "all-time" is seeded.
    SuuntoAppSensorDescription(
        key="training_records",
        translation_key="training_records",
        native_unit_of_measurement=UnitOfTime.DAYS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("records", "longest_streak_days"),
        attributes_fn=_records_attrs,
    ),
    # Same personal-records shape as above, scoped to the current calendar
    # month - resets on the 1st, see coordinator._workouts_since.
    SuuntoAppSensorDescription(
        key="training_records_month",
        translation_key="training_records_month",
        native_unit_of_measurement=UnitOfTime.DAYS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("records_month", "longest_streak_days"),
        attributes_fn=_records_month_attrs,
    ),
    # Same personal-records shape again, scoped to the current calendar year -
    # a "training year in review" snapshot. Resets on Jan 1, see
    # coordinator._async_deep_scan for why this one (unlike the month
    # version) needs the deep-scan seed.
    SuuntoAppSensorDescription(
        key="training_records_year",
        translation_key="training_records_year",
        native_unit_of_measurement=UnitOfTime.DAYS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("records_year", "longest_streak_days"),
        attributes_fn=_records_year_attrs,
    ),
    # Current active streak (days), distinct from training_records' all-time
    # "longest streak ever" - this one resets to 0 the moment a day is
    # skipped, see coordinator._current_streak.
    SuuntoAppSensorDescription(
        key="current_streak",
        translation_key="current_streak",
        native_unit_of_measurement=UnitOfTime.DAYS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.get("current_streak"),
    ),
    # Standard-distance personal bests (1K/5K/10K/half/full marathon), foot
    # activities only - state is how many distances have a recorded best so
    # far (0-5); each one's time (seconds) + workout rides in attributes.
    # Tracked from install/update onward only, see coordinator._best_efforts.
    SuuntoAppSensorDescription(
        key="best_efforts",
        translation_key="best_efforts",
        value_fn=lambda d: len(d.get("best_efforts") or {}),
        attributes_fn=_best_effort_attrs,
    ),
    # --- Per-workout derived ---
    SuuntoAppSensorDescription(
        key="last_pct_hrmax",
        translation_key="last_pct_hrmax",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "pct_hrmax"),
    ),
    SuuntoAppSensorDescription(
        key="last_cal_per_km",
        translation_key="last_cal_per_km",
        native_unit_of_measurement="kcal/km",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "cal_per_km"),
    ),
    SuuntoAppSensorDescription(
        key="last_ascent_rate",
        translation_key="last_ascent_rate",
        native_unit_of_measurement="m/h",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "ascent_rate_m_h"),
    ),
    SuuntoAppSensorDescription(
        key="last_stride",
        translation_key="last_stride",
        native_unit_of_measurement=UnitOfLength.METERS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("workout", "stride_length_m"),
    ),
    # --- Training load ---
    SuuntoAppSensorDescription(
        key="fitness_ctl",
        translation_key="fitness_ctl",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("load", "ctl"),
    ),
    SuuntoAppSensorDescription(
        key="fatigue_atl",
        translation_key="fatigue_atl",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("load", "atl"),
    ),
    SuuntoAppSensorDescription(
        key="form_tsb",
        translation_key="form_tsb",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("load", "tsb"),
    ),
    SuuntoAppSensorDescription(
        key="acwr",
        translation_key="acwr",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("load", "acwr"),
    ),
    SuuntoAppSensorDescription(
        key="training_suggestion",
        translation_key="training_suggestion",
        device_class=SensorDeviceClass.ENUM,
        options=["rest", "easy", "moderate", "hard"],
        value_fn=_section("load", "suggestion"),
    ),
    # Form (TSB) tomorrow if today is the last load, with the full rest
    # projection in attributes. `series` is chart data, kept out of the recorder.
    SuuntoAppSensorDescription(
        key="form_forecast",
        translation_key="form_forecast",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("forecast", "tomorrow_tsb"),
        attributes_fn=_forecast_attrs,
    ),
    # One-sentence summary of today, in the Home Assistant language.
    SuuntoAppSensorDescription(
        key="daily_brief",
        translation_key="daily_brief",
        value_fn=lambda d: d.get("brief"),
    ),
    # --- Patterns in your own history (patterns.py) ---
    # Sleep Regularity Index (-100..100) over the last four weeks of nights,
    # average bed/wake times and their spread in attributes.
    SuuntoAppSensorDescription(
        key="sleep_regularity",
        translation_key="sleep_regularity",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("sleep_regularity", "index"),
        attributes_fn=_attrs_except("sleep_regularity", "index"),
    ),
    # Minutes the mid-sleep point shifts later on Friday/Saturday nights.
    SuuntoAppSensorDescription(
        key="social_jetlag",
        translation_key="social_jetlag",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("social_jetlag", "minutes"),
        attributes_fn=_attrs_except("social_jetlag", "minutes"),
    ),
    # Heart-rate drift against speed in the newest workout long enough to
    # judge (40+ min after warm-up, with GPS), recent ones in `history`.
    SuuntoAppSensorDescription(
        key="aerobic_decoupling",
        translation_key="aerobic_decoupling",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("decoupling", "decoupling_pct"),
        attributes_fn=_decoupling_attrs,
    ),
    # The strongest "with vs without" pattern as a sentence in the Home
    # Assistant language; all findings (structured + text) in `insights`.
    SuuntoAppSensorDescription(
        key="personal_insights",
        translation_key="personal_insights",
        value_fn=_insights_state,
        attributes_fn=_attrs_except("insights"),
    ),
    # --- Commutes (Suunto's COMMUTE tag) ---
    SuuntoAppSensorDescription(
        key="commute_month",
        translation_key="commute_month",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda d: ((d.get("commute") or {}).get("month") or {}).get("distance_km"),
        attributes_fn=_commute_attrs_for("month"),
    ),
    SuuntoAppSensorDescription(
        key="commute_year",
        translation_key="commute_year",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda d: ((d.get("commute") or {}).get("year") or {}).get("distance_km"),
        attributes_fn=_commute_attrs_for("year"),
    ),
    # --- Recovery baselines & readiness ---
    SuuntoAppSensorDescription(
        key="readiness",
        translation_key="readiness",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("baseline", "readiness"),
        attributes_fn=_readiness_attrs,
    ),
    SuuntoAppSensorDescription(
        key="hrv_baseline",
        translation_key="hrv_baseline",
        native_unit_of_measurement=UNIT_MS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("baseline", "hrv_baseline"),
    ),
    SuuntoAppSensorDescription(
        key="hrv_status",
        translation_key="hrv_status",
        device_class=SensorDeviceClass.ENUM,
        options=["low", "balanced", "high"],
        value_fn=_section("baseline", "hrv_status"),
    ),
    SuuntoAppSensorDescription(
        key="resting_hr",
        translation_key="resting_hr",
        native_unit_of_measurement=UNIT_BPM,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("baseline", "resting_hr"),
    ),
    SuuntoAppSensorDescription(
        key="resting_hr_baseline",
        translation_key="resting_hr_baseline",
        native_unit_of_measurement=UNIT_BPM,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("baseline", "resting_hr_baseline"),
    ),
    # --- Fitness (VO2max / fitness age) ---
    # Suunto derives these from runs and walks only, so they update on those
    # workouts and simply hold between them; `measured_at` shows the age.
    SuuntoAppSensorDescription(
        key="vo2max",
        translation_key="vo2max",
        native_unit_of_measurement=UNIT_VO2MAX,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("fitness", "vo2max"),
        attributes_fn=_fitness_attrs,
    ),
    SuuntoAppSensorDescription(
        key="estimated_vo2max",
        translation_key="estimated_vo2max",
        native_unit_of_measurement=UNIT_VO2MAX,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("fitness", "estimated_vo2max"),
        attributes_fn=_fitness_attrs,
    ),
    SuuntoAppSensorDescription(
        key="fitness_age",
        translation_key="fitness_age",
        native_unit_of_measurement=UNIT_YEARS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("fitness", "fitness_age"),
        attributes_fn=_fitness_attrs,
    ),
    # --- Weekly volume ---
    SuuntoAppSensorDescription(
        key="weekly_distance",
        translation_key="weekly_distance",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("weekly", "distance_km"),
    ),
    SuuntoAppSensorDescription(
        key="weekly_time",
        translation_key="weekly_time",
        native_unit_of_measurement=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("weekly", "time_hours"),
    ),
    # Rolling 7-day step total - read back from the "steps" long-term
    # statistic (coordinator._async_weekly_steps), unlike distance/time above
    # which are summed directly from the 90-day workout window: steps come
    # from the 24/7 stream, not workouts, so there is no per-workout list to
    # sum here.
    SuuntoAppSensorDescription(
        key="weekly_steps",
        translation_key="weekly_steps",
        native_unit_of_measurement=UNIT_STEPS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_section("weekly", "steps"),
    ),
    # --- Counts ---
    SuuntoAppSensorDescription(
        key="workouts_7d",
        translation_key="workouts_7d",
        native_unit_of_measurement=UNIT_WORKOUTS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.get("count_7d"),
    ),
    SuuntoAppSensorDescription(
        key="workouts_30d",
        translation_key="workouts_30d",
        native_unit_of_measurement=UNIT_WORKOUTS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.get("count_30d"),
    ),
    # Recent workouts list - state is the count, the list rides in attributes
    # (render with a markdown/flex-table card). Reuses the fetched 90d list.
    SuuntoAppSensorDescription(
        key="workouts_recent",
        translation_key="workouts_recent",
        native_unit_of_measurement=UNIT_WORKOUTS,
        value_fn=lambda d: len(d.get("recent_workouts") or []),
        attributes_fn=lambda d: {"workouts": d.get("recent_workouts") or []},
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SuuntoAppConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Suunto App sensors from a config entry."""
    runtime = entry.runtime_data
    coordinators = {SOURCE_FAST: runtime.fast, SOURCE_DAILY: runtime.daily}
    async_add_entities(
        SuuntoAppSensor(coordinators[description.source], entry, description)
        for description in SENSORS
    )
    # One distance sensor per piece of gear the user defined in the options
    # (chain, tyres, shoes...). Changing the options reloads the entry, so
    # this list is always current.
    gear_items = [g for g in entry.options.get(CONF_GEAR) or [] if g.get("id")]
    async_add_entities(SuuntoGearSensor(runtime.daily, entry, gear) for gear in gear_items)
    # A removed piece of gear would otherwise linger as a dead entity.
    prefix = f"{entry.entry_id}_gear_"
    wanted = {f"{prefix}{gear['id']}" for gear in gear_items}
    registry = er.async_get(hass)
    for registered in er.async_entries_for_config_entry(registry, entry.entry_id):
        if registered.unique_id.startswith(prefix) and registered.unique_id not in wanted:
            registry.async_remove(registered.entity_id)
    # The AI insight and weekly summary exist only while an ai_task entity is
    # picked in the options.
    if runtime.ai is not None:
        async_add_entities([SuuntoAiInsightSensor(runtime.ai, entry)])
    if runtime.weekly is not None:
        async_add_entities([SuuntoAiWeeklySensor(runtime.weekly, entry)])
    for runner, suffix in ((runtime.ai, "ai_insight"), (runtime.weekly, "ai_weekly_summary")):
        if runner is None and (
            entity_id := registry.async_get_entity_id(
                "sensor", DOMAIN, f"{entry.entry_id}_{suffix}"
            )
        ):
            registry.async_remove(entity_id)
    # The calendar feed's link - only while "Calendar link for others" is on.
    if entry.options.get(
        CONF_CALENDAR_FEED_ENABLED, DEFAULT_CALENDAR_FEED_ENABLED
    ) and entry.data.get(CONF_CALENDAR_FEED_TOKEN):
        async_add_entities([SuuntoCalendarFeedSensor(entry)])
    elif entity_id := registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_calendar_feed"
    ):
        registry.async_remove(entity_id)


class SuuntoAppSensor(
    CoordinatorEntity[DataUpdateCoordinator[dict[str, Any]]], SensorEntity
):
    """A single Suunto App metric."""

    entity_description: SuuntoAppSensorDescription
    _attr_has_entity_name = True
    # Long lists only a dashboard reads from the live state, kept out of the
    # recorder. This MUST be a class attribute: HA folds it into the state info
    # once, in Entity.__init_subclass__, and never reads an instance value (an
    # earlier per-description version set it in __init__ and did nothing, so
    # every route went into the database). The keys are unique to the sensors
    # meant: route (last_workout_location), series (form_forecast), workouts
    # (recent_workouts), activities (lifetime_by_activity), laps
    # (last_workout_laps), history (aerobic_decoupling), insights
    # (personal_insights).
    _unrecorded_attributes = frozenset(
        {"route", "series", "workouts", "activities", "laps", "history", "insights"}
    )

    def __init__(
        self,
        coordinator: DataUpdateCoordinator[dict[str, Any]],
        entry: SuuntoAppConfigEntry,
        description: SuuntoAppSensorDescription,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        if (precision := _DISPLAY_PRECISION.get(description.key)) is not None:
            self._attr_suggested_display_precision = precision
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = suunto_device_info(entry)

    @property
    def native_value(self) -> Any:
        """Return the current value."""
        if self.coordinator.data is None:
            return None
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra attributes (e.g. the recent-workouts list), if any."""
        if self.coordinator.data is None or self.entity_description.attributes_fn is None:
            return None
        return self.entity_description.attributes_fn(self.coordinator.data)



class SuuntoGearSensor(
    CoordinatorEntity[DataUpdateCoordinator[dict[str, Any]]], SensorEntity
):
    """Distance on one user-defined piece of gear (see coordinator._gear_snapshot)."""

    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = UnitOfLength.KILOMETERS
    _attr_device_class = SensorDeviceClass.DISTANCE
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_suggested_display_precision = 0
    _attr_icon = "mdi:wrench-clock"

    def __init__(
        self,
        coordinator: DataUpdateCoordinator[dict[str, Any]],
        entry: SuuntoAppConfigEntry,
        gear: dict[str, Any],
    ) -> None:
        """Initialize the gear sensor."""
        super().__init__(coordinator)
        self._gear_id = gear["id"]
        # The user's own name for it ("Chain", "Road tyres"), not a translation.
        self._attr_name = gear.get("name") or "Gear"
        self._attr_unique_id = f"{entry.entry_id}_gear_{self._gear_id}"
        self._attr_device_info = suunto_device_info(entry)

    def _gear(self) -> dict[str, Any]:
        return ((self.coordinator.data or {}).get("gear") or {}).get(self._gear_id) or {}

    @property
    def native_value(self) -> Any:
        """Return the distance on this gear."""
        return self._gear().get("distance_km")

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the service interval, what is left of it, and the sport."""
        gear = self._gear()
        if not gear:
            return None
        return {
            "activity": gear.get("activity"),
            "interval_km": gear.get("interval_km"),
            "remaining_km": gear.get("remaining_km"),
            "service_due": gear.get("service_due"),
        }


class SuuntoAiInsightSensor(SensorEntity):
    """The daily AI insight: headline as the state, the rest as attributes."""

    _attr_has_entity_name = True
    _attr_translation_key = "ai_insight"
    _attr_should_poll = False
    # Long text is only useful live on a card, never worth keeping in history.
    _unrecorded_attributes = frozenset(
        {"sections", "summary", "advice", "warning", "error"}
    )

    def __init__(self, insight: SuuntoAiInsight, entry: SuuntoAppConfigEntry) -> None:
        """Initialize the sensor."""
        self._insight = insight
        self._attr_unique_id = f"{entry.entry_id}_ai_insight"
        self._attr_device_info = suunto_device_info(entry)

    async def async_added_to_hass(self) -> None:
        """Follow the insight's updates."""
        self.async_on_remove(self._insight.async_add_listener(self.async_write_ha_state))

    @property
    def native_value(self) -> str | None:
        """Return the headline."""
        result = self._insight.result or {}
        headline = result.get("headline") or result.get("summary")
        return headline[:MAX_STATE_LENGTH] if headline else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the full analysis plus when and how it was made."""
        result = self._insight.result or {}
        return {
            "status": result.get("status"),
            # {"sleep" | "recovery" | "training" | "activity": {"status", "text"}},
            # in display order; a section with no data is left out.
            "sections": result.get("sections") or {},
            # Only on a plain-text answer (no structured output support).
            "summary": result.get("summary"),
            "advice": result.get("advice") or [],
            "warning": result.get("warning"),
            "for_date": result.get("for_date"),
            "generated_at": result.get("generated_at"),
            "sleep_night": result.get("sleep_night"),
            "sleep_stale": result.get("sleep_stale"),
            "ai_task_entity": self._insight.ai_task_entity,
            "generating": self._insight.running,
            # The "Automatic AI insight" switch is off: no automatic runs.
            "paused": not self._insight.enabled,
            "error": self._insight.last_error,
        }


class SuuntoAiWeeklySensor(SensorEntity):
    """The weekly AI summary: headline as the state, the rest as attributes.

    Same attribute shape as the daily AI insight sensor, so the same card
    shows either; ``week_start``/``for_date`` bound the week it covers.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "ai_weekly_summary"
    _attr_should_poll = False
    _unrecorded_attributes = frozenset(
        {"sections", "summary", "advice", "warning", "error"}
    )

    def __init__(self, weekly: SuuntoAiWeekly, entry: SuuntoAppConfigEntry) -> None:
        """Initialize the sensor."""
        self._weekly = weekly
        self._attr_unique_id = f"{entry.entry_id}_ai_weekly_summary"
        self._attr_device_info = suunto_device_info(entry)

    async def async_added_to_hass(self) -> None:
        """Follow the summary's updates."""
        self.async_on_remove(self._weekly.async_add_listener(self.async_write_ha_state))

    @property
    def native_value(self) -> str | None:
        """Return the headline."""
        result = self._weekly.result or {}
        headline = result.get("headline") or result.get("summary")
        return headline[:MAX_STATE_LENGTH] if headline else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the full summary plus the week and the schedule."""
        result = self._weekly.result or {}
        return {
            "status": result.get("status"),
            "sections": result.get("sections") or {},
            "summary": result.get("summary"),
            "advice": result.get("advice") or [],
            "warning": result.get("warning"),
            "week_start": result.get("week_start"),
            "for_date": result.get("for_date"),
            "generated_at": result.get("generated_at"),
            "weekday": self._weekly.weekday,
            "hour": self._weekly.hour,
            "ai_task_entity": self._weekly.ai_task_entity,
            "generating": self._weekly.running,
            "paused": not self._weekly.enabled,
            "error": self._weekly.last_error,
        }


class SuuntoCalendarFeedSensor(SensorEntity):
    """The link to the workouts calendar feed (calendar_feed.py), to paste
    into a phone's or Google's "subscribe to a calendar". Exists only while
    "Calendar link for others" is on; anyone with the link sees the workouts
    of the last 90 days."""

    _attr_has_entity_name = True
    _attr_translation_key = "calendar_feed"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, entry: SuuntoAppConfigEntry) -> None:
        """Initialize the sensor."""
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_calendar_feed"
        self._attr_device_info = suunto_device_info(entry)

    @property
    def available(self) -> bool:
        return bool(self._entry.data.get(CONF_CALENDAR_FEED_TOKEN))

    @property
    def native_value(self) -> str | None:
        token = self._entry.data.get(CONF_CALENDAR_FEED_TOKEN)
        return feed_url(self.hass, token) if token else None
