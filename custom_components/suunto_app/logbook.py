"""Readable logbook entries for the integration's bus events.

Without this the logbook shows nothing for suunto_app_new_workout and the
others (only the event entities' "event fired" lines). With it:
"Suunto Michał new workout: Cycling, 32.4 km, 1:12 h, TSS 85" or "Suunto
Michał new record: Cycling: farthest workout 84.2 km (was 80.1 km)".

Logbook text is not run through Home Assistant's translations, so the few
phrases live here in the 15 languages of the integration, picked by the
server language. The readiness word comes from brief.py, so it reads the
same as on the daily brief sensor.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er

from .brief import _PHRASES as _BRIEF_PHRASES
from .const import (
    DOMAIN,
    EVENT_AI_INSIGHT,
    EVENT_AI_WEEKLY,
    EVENT_NEW_RECORD,
    EVENT_NEW_WORKOUT,
    EVENT_WOKE_UP,
)

_PHRASES: dict[str, dict[str, str]] = {
    "en": {
        "workout": "new workout: {details}",
        "record": "new record: {details}",
        "woke_up": "woke up after {sleep} of sleep",
        "woke_up_unknown": "last night's sleep synced",
        "ai_daily": "daily AI insight: {headline}",
        "ai_weekly": "weekly AI summary: {headline}",
    },
    "pl": {
        "workout": "nowy trening: {details}",
        "record": "nowy rekord: {details}",
        "woke_up": "pobudka po {sleep} snu",
        "woke_up_unknown": "sen z ostatniej nocy zsynchronizowany",
        "ai_daily": "dzienna analiza AI: {headline}",
        "ai_weekly": "tygodniowe podsumowanie AI: {headline}",
    },
    "de": {
        "workout": "neues Training: {details}",
        "record": "neuer Rekord: {details}",
        "woke_up": "aufgewacht nach {sleep} Schlaf",
        "woke_up_unknown": "Schlaf der letzten Nacht synchronisiert",
        "ai_daily": "tägliche KI-Analyse: {headline}",
        "ai_weekly": "wöchentliche KI-Zusammenfassung: {headline}",
    },
    "fr": {
        "workout": "nouvel entraînement : {details}",
        "record": "nouveau record : {details}",
        "woke_up": "réveil après {sleep} de sommeil",
        "woke_up_unknown": "sommeil de la nuit dernière synchronisé",
        "ai_daily": "analyse IA du jour : {headline}",
        "ai_weekly": "résumé IA de la semaine : {headline}",
    },
    "es": {
        "workout": "nuevo entrenamiento: {details}",
        "record": "nuevo récord: {details}",
        "woke_up": "despertar tras {sleep} de sueño",
        "woke_up_unknown": "sueño de anoche sincronizado",
        "ai_daily": "análisis diario de IA: {headline}",
        "ai_weekly": "resumen semanal de IA: {headline}",
    },
    "it": {
        "workout": "nuovo allenamento: {details}",
        "record": "nuovo record: {details}",
        "woke_up": "sveglia dopo {sleep} di sonno",
        "woke_up_unknown": "sonno della scorsa notte sincronizzato",
        "ai_daily": "analisi IA del giorno: {headline}",
        "ai_weekly": "riepilogo IA della settimana: {headline}",
    },
    "nl": {
        "workout": "nieuwe training: {details}",
        "record": "nieuw record: {details}",
        "woke_up": "wakker na {sleep} slaap",
        "woke_up_unknown": "slaap van afgelopen nacht gesynchroniseerd",
        "ai_daily": "dagelijkse AI-analyse: {headline}",
        "ai_weekly": "wekelijkse AI-samenvatting: {headline}",
    },
    "pt": {
        "workout": "novo treino: {details}",
        "record": "novo recorde: {details}",
        "woke_up": "acordou após {sleep} de sono",
        "woke_up_unknown": "sono da noite passada sincronizado",
        "ai_daily": "análise diária de IA: {headline}",
        "ai_weekly": "resumo semanal de IA: {headline}",
    },
    "uk": {
        "workout": "нове тренування: {details}",
        "record": "новий рекорд: {details}",
        "woke_up": "прокидання після {sleep} сну",
        "woke_up_unknown": "сон минулої ночі синхронізовано",
        "ai_daily": "щоденний аналіз ШІ: {headline}",
        "ai_weekly": "тижневий підсумок ШІ: {headline}",
    },
    "ru": {
        "workout": "новая тренировка: {details}",
        "record": "новый рекорд: {details}",
        "woke_up": "пробуждение после {sleep} сна",
        "woke_up_unknown": "сон прошлой ночи синхронизирован",
        "ai_daily": "ежедневный анализ ИИ: {headline}",
        "ai_weekly": "недельная сводка ИИ: {headline}",
    },
    "fi": {
        "workout": "uusi harjoitus: {details}",
        "record": "uusi ennätys: {details}",
        "woke_up": "heräsi {sleep} unen jälkeen",
        "woke_up_unknown": "viime yön uni synkronoitu",
        "ai_daily": "päivittäinen AI-analyysi: {headline}",
        "ai_weekly": "viikoittainen AI-yhteenveto: {headline}",
    },
    "sv": {
        "workout": "nytt träningspass: {details}",
        "record": "nytt rekord: {details}",
        "woke_up": "vaknade efter {sleep} sömn",
        "woke_up_unknown": "nattens sömn synkad",
        "ai_daily": "daglig AI-insikt: {headline}",
        "ai_weekly": "veckovis AI-sammanfattning: {headline}",
    },
    "da": {
        "workout": "ny træning: {details}",
        "record": "ny rekord: {details}",
        "woke_up": "vågnede efter {sleep} søvn",
        "woke_up_unknown": "søvn fra i nat synkroniseret",
        "ai_daily": "daglig AI-analyse: {headline}",
        "ai_weekly": "ugentlig AI-opsummering: {headline}",
    },
    "nb": {
        "workout": "ny treningsøkt: {details}",
        "record": "ny rekord: {details}",
        "woke_up": "våknet etter {sleep} søvn",
        "woke_up_unknown": "nattens søvn er synkronisert",
        "ai_daily": "daglig AI-analyse: {headline}",
        "ai_weekly": "ukentlig AI-oppsummering: {headline}",
    },
    "cs": {
        "workout": "nový trénink: {details}",
        "record": "nový rekord: {details}",
        "woke_up": "probuzení po {sleep} spánku",
        "woke_up_unknown": "spánek z poslední noci synchronizován",
        "ai_daily": "denní AI analýza: {headline}",
        "ai_weekly": "týdenní AI shrnutí: {headline}",
    },
}

# Record names and the bits around their values, for the new-record line:
# "Cycling: farthest workout 84.2 km (was 80.1 km)".
_RECORD_NAMES: dict[str, dict[str, str]] = {
    "en": {
        "farthest_workout": "farthest workout",
        "longest_workout": "longest workout",
        "hardest_workout": "hardest workout",
        "biggest_climb": "biggest climb",
        "fastest_pace": "fastest pace",
        "longest_streak": "longest streak",
        "best_effort": "best {distance}",
        "days": "{n} days",
        "was": "was {previous}",
    },
    "pl": {
        "farthest_workout": "najdalszy trening",
        "longest_workout": "najdłuższy trening",
        "hardest_workout": "najcięższy trening",
        "biggest_climb": "największe przewyższenie",
        "fastest_pace": "najszybsze tempo",
        "longest_streak": "najdłuższa seria",
        "best_effort": "najlepsze {distance}",
        "days": "{n} dni",
        "was": "poprzednio {previous}",
    },
    "de": {
        "farthest_workout": "weitestes Training",
        "longest_workout": "längstes Training",
        "hardest_workout": "härtestes Training",
        "biggest_climb": "größter Anstieg",
        "fastest_pace": "schnellstes Tempo",
        "longest_streak": "längste Serie",
        "best_effort": "Bestzeit {distance}",
        "days": "{n} Tage",
        "was": "vorher {previous}",
    },
    "fr": {
        "farthest_workout": "plus longue distance",
        "longest_workout": "plus longue durée",
        "hardest_workout": "entraînement le plus dur",
        "biggest_climb": "plus gros dénivelé",
        "fastest_pace": "allure la plus rapide",
        "longest_streak": "plus longue série",
        "best_effort": "meilleur {distance}",
        "days": "{n} jours",
        "was": "avant {previous}",
    },
    "es": {
        "farthest_workout": "mayor distancia",
        "longest_workout": "mayor duración",
        "hardest_workout": "entrenamiento más duro",
        "biggest_climb": "mayor desnivel",
        "fastest_pace": "ritmo más rápido",
        "longest_streak": "racha más larga",
        "best_effort": "mejor {distance}",
        "days": "{n} días",
        "was": "antes {previous}",
    },
    "it": {
        "farthest_workout": "distanza più lunga",
        "longest_workout": "durata più lunga",
        "hardest_workout": "allenamento più duro",
        "biggest_climb": "dislivello maggiore",
        "fastest_pace": "passo più veloce",
        "longest_streak": "serie più lunga",
        "best_effort": "miglior {distance}",
        "days": "{n} giorni",
        "was": "prima {previous}",
    },
    "nl": {
        "farthest_workout": "verste training",
        "longest_workout": "langste training",
        "hardest_workout": "zwaarste training",
        "biggest_climb": "grootste klim",
        "fastest_pace": "snelste tempo",
        "longest_streak": "langste reeks",
        "best_effort": "beste {distance}",
        "days": "{n} dagen",
        "was": "was {previous}",
    },
    "pt": {
        "farthest_workout": "maior distância",
        "longest_workout": "maior duração",
        "hardest_workout": "treino mais duro",
        "biggest_climb": "maior subida",
        "fastest_pace": "ritmo mais rápido",
        "longest_streak": "maior sequência",
        "best_effort": "melhor {distance}",
        "days": "{n} dias",
        "was": "antes {previous}",
    },
    "uk": {
        "farthest_workout": "найдальше тренування",
        "longest_workout": "найдовше тренування",
        "hardest_workout": "найважче тренування",
        "biggest_climb": "найбільший підйом",
        "fastest_pace": "найшвидший темп",
        "longest_streak": "найдовша серія",
        "best_effort": "найкращий час на {distance}",
        "days": "{n} дн.",
        "was": "було {previous}",
    },
    "ru": {
        "farthest_workout": "самая дальняя тренировка",
        "longest_workout": "самая долгая тренировка",
        "hardest_workout": "самая тяжелая тренировка",
        "biggest_climb": "самый большой подъем",
        "fastest_pace": "самый быстрый темп",
        "longest_streak": "самая длинная серия",
        "best_effort": "лучшее время на {distance}",
        "days": "{n} дн.",
        "was": "было {previous}",
    },
    "fi": {
        "farthest_workout": "pisin matka",
        "longest_workout": "pisin harjoitus",
        "hardest_workout": "rankin harjoitus",
        "biggest_climb": "suurin nousu",
        "fastest_pace": "nopein vauhti",
        "longest_streak": "pisin putki",
        "best_effort": "paras {distance}",
        "days": "{n} päivää",
        "was": "ennen {previous}",
    },
    "sv": {
        "farthest_workout": "längsta distans",
        "longest_workout": "längsta passet",
        "hardest_workout": "tuffaste passet",
        "biggest_climb": "största stigning",
        "fastest_pace": "snabbaste tempo",
        "longest_streak": "längsta svit",
        "best_effort": "bästa {distance}",
        "days": "{n} dagar",
        "was": "tidigare {previous}",
    },
    "da": {
        "farthest_workout": "længste distance",
        "longest_workout": "længste træning",
        "hardest_workout": "hårdeste træning",
        "biggest_climb": "største stigning",
        "fastest_pace": "hurtigste tempo",
        "longest_streak": "længste stime",
        "best_effort": "bedste {distance}",
        "days": "{n} dage",
        "was": "før {previous}",
    },
    "nb": {
        "farthest_workout": "lengste distanse",
        "longest_workout": "lengste økt",
        "hardest_workout": "hardeste økt",
        "biggest_climb": "største stigning",
        "fastest_pace": "raskeste tempo",
        "longest_streak": "lengste rekke",
        "best_effort": "beste {distance}",
        "days": "{n} dager",
        "was": "før {previous}",
    },
    "cs": {
        "farthest_workout": "nejdelší vzdálenost",
        "longest_workout": "nejdelší trénink",
        "hardest_workout": "nejnáročnější trénink",
        "biggest_climb": "největší stoupání",
        "fastest_pace": "nejrychlejší tempo",
        "longest_streak": "nejdelší série",
        "best_effort": "nejlepší {distance}",
        "days": "{n} dní",
        "was": "dříve {previous}",
    },
}

# A best effort's distance as shown (STANDARD_DISTANCES_M keys).
_DISTANCES = {"1k": (1, 0), "5k": (5, 0), "10k": (10, 0), "half_marathon": (21.1, 1), "marathon": (42.2, 1)}

# Event -> the event entity it shows up under (event.py's unique_id key).
_ENTITY_KEYS = {
    EVENT_NEW_WORKOUT: "workout",
    EVENT_WOKE_UP: "woke_up",
    EVENT_NEW_RECORD: "record",
    EVENT_AI_INSIGHT: "ai_report",
    EVENT_AI_WEEKLY: "ai_report",
}


def _language(hass: HomeAssistant) -> str:
    language = (hass.config.language or "en").split("-")[0].lower()
    return language if language in _PHRASES else "en"


def _number(value: float, decimals: int, language: str) -> str:
    text = f"{value:.{decimals}f}"
    return text if language == "en" else text.replace(".", ",")


def _hours_minutes(minutes: float) -> str:
    """95 -> "1:35 h", 45 -> "45 min"."""
    total = round(minutes)
    if total < 60:
        return f"{total} min"
    return f"{total // 60}:{total % 60:02d} h"


def workout_details(data: dict[str, Any], language: str) -> str:
    """"Cycling, 32.4 km, 1:12 h, TSS 85" from the new-workout event data."""
    parts = [str(data.get("activity") or "?")]
    if meters := data.get("distance_meters"):
        parts.append(f"{_number(meters / 1000, 1, language)} km")
    if minutes := data.get("duration_minutes"):
        parts.append(_hours_minutes(minutes))
    if tss := data.get("tss"):
        parts.append(f"TSS {round(tss)}")
    return ", ".join(parts)


def _clock(seconds: float) -> str:
    """1295 -> "21:35", 5025 -> "1:23:45"."""
    total = round(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _record_value(data: dict[str, Any], value: Any, language: str) -> str:
    """A record's value in its unit: "84.2 km", "1:35 h", "4:35 /km"..."""
    if value is None:
        return "-"
    names = _RECORD_NAMES.get(language, _RECORD_NAMES["en"])
    unit = data.get("unit")
    if unit == "m":
        if data.get("record") == "farthest_workout":
            return f"{_number(value / 1000, 1, language)} km"
        return f"{round(value)} m"
    if unit == "min":
        return _hours_minutes(value)
    if unit == "TSS":
        return f"TSS {round(value)}"
    if unit == "min/km":
        return f"{_clock(value * 60)} /km"
    if unit == "d":
        return names["days"].format(n=round(value))
    if unit == "s":
        return _clock(value)
    return str(value)


def record_details(data: dict[str, Any], language: str) -> str:
    """"Cycling: farthest workout 84.2 km (was 80.1 km)" from the event data."""
    names = _RECORD_NAMES.get(language, _RECORD_NAMES["en"])
    kind = data.get("record")
    if kind == "best_effort":
        km, decimals = _DISTANCES.get(data.get("distance"), (0, 0))
        name = names["best_effort"].format(distance=f"{_number(km, decimals, language)} km")
    else:
        name = names.get(kind, str(kind))
    text = f"{name} {_record_value(data, data.get('value'), language)}"
    if data.get("previous") is not None:
        was = names["was"].format(previous=_record_value(data, data["previous"], language))
        text += f" ({was})"
    if kind != "longest_streak" and data.get("activity"):
        text = f"{data['activity']}: {text}"
    return text


def describe(event_type: str, data: dict[str, Any], language: str) -> str:
    """The logbook message for one event (pure)."""
    phrases = _PHRASES.get(language, _PHRASES["en"])
    if event_type == EVENT_NEW_WORKOUT:
        return phrases["workout"].format(details=workout_details(data, language))
    if event_type == EVENT_NEW_RECORD:
        return phrases["record"].format(details=record_details(data, language))
    if event_type == EVENT_WOKE_UP:
        hours = data.get("sleep_hours")
        if not hours:
            return phrases["woke_up_unknown"]
        text = phrases["woke_up"].format(sleep=_hours_minutes(hours * 60))
        if (value := data.get("readiness")) is not None:
            brief = _BRIEF_PHRASES.get(language, _BRIEF_PHRASES["en"])
            text += ", " + brief["readiness"].format(value=round(value))
        return text
    key = "ai_daily" if event_type == EVENT_AI_INSIGHT else "ai_weekly"
    return phrases[key].format(headline=data.get("headline") or "-")


@callback
def async_describe_events(
    hass: HomeAssistant,
    async_describe_event: Callable[[str, str, Callable[[Event], dict[str, str]]], None],
) -> None:
    """Describe the integration's bus events for the logbook."""

    @callback
    def _describe(event: Event) -> dict[str, str]:
        data = event.data
        entry_id = data.get("entry_id")
        entry = hass.config_entries.async_get_entry(entry_id) if entry_id else None
        result = {
            "name": entry.title if entry else "Suunto",
            "message": describe(event.event_type, data, _language(hass)),
        }
        if entry_id and (
            entity_id := er.async_get(hass).async_get_entity_id(
                "event", DOMAIN, f"{entry_id}_event_{_ENTITY_KEYS[event.event_type]}"
            )
        ):
            result["entity_id"] = entity_id
        return result

    for event_type in _ENTITY_KEYS:
        async_describe_event(DOMAIN, event_type, _describe)
