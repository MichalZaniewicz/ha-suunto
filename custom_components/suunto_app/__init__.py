"""The Suunto App (unofficial) integration."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers import config_validation as cv, issue_registry as ir
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .ai_insight import SuuntoAiInsight
from .ai_weekly import SuuntoAiWeekly
from .api import SportsTrackerClient
from .calendar_feed import async_register_calendar_feed_view, new_token
from .const import (
    CONF_AI_CONTEXT,
    CONF_AI_HOUR,
    CONF_AI_LANGUAGE,
    CONF_AI_TASK_ENTITY,
    CONF_AI_WEEKLY_DAY,
    CONF_AI_WEEKLY_HOUR,
    CONF_CALENDAR_FEED_ENABLED,
    CONF_CALENDAR_FEED_TOKEN,
    CONF_FAST_SCAN_INTERVAL,
    CONF_SCAN_INTERVAL,
    CONF_SESSION_KEY,
    DEFAULT_AI_HOUR,
    DEFAULT_AI_WEEKLY_DAY,
    DEFAULT_AI_WEEKLY_HOUR,
    DEFAULT_CALENDAR_FEED_ENABLED,
    DEFAULT_FAST_SCAN_INTERVAL_MINUTES,
    DEFAULT_SCAN_INTERVAL_MINUTES,
    DOMAIN,
    PLATFORMS,
)
from .coordinator import SuuntoActivityCoordinator, SuuntoDailyCoordinator
from .health import STREAMS, StreamHealth
from .llm_api import async_setup_llm_api, async_unload_llm_api
from .services import async_setup_services

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


@dataclass
class SuuntoAppRuntimeData:
    """Holds both coordinators for a config entry."""

    fast: SuuntoActivityCoordinator
    daily: SuuntoDailyCoordinator
    # Only when an ai_task entity is picked in the options.
    ai: SuuntoAiInsight | None = None
    weekly: SuuntoAiWeekly | None = None


type SuuntoAppConfigEntry = ConfigEntry[SuuntoAppRuntimeData]


def suunto_device_info(entry: SuuntoAppConfigEntry) -> DeviceInfo:
    """Shared device descriptor for every Suunto App entity (one device/entry).

    Model/manufacturer come from the last workout's recorded gear
    (SummaryExtension.gear), read off the daily coordinator's data at entity
    setup time - which runs after its first refresh (see async_setup_entry
    below), so this reflects real data on everything but a brand-new account
    with no workout history yet. If the model becomes known (or changes) on a
    later cycle, the daily coordinator pushes that update straight into the
    device registry itself (see SuuntoDailyCoordinator._sync_device_registry).
    """
    daily_data = entry.runtime_data.daily.data if entry.runtime_data else None
    device = (daily_data or {}).get("device") or {}
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=entry.title,
        manufacturer=device.get("manufacturer") or "Suunto",
        model=device.get("model") or "Suunto App (unofficial)",
    )


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the read-only actions (services.py), once for all accounts."""
    async_setup_services(hass)
    return True


async def async_setup_entry(
    hass: HomeAssistant, entry: SuuntoAppConfigEntry
) -> bool:
    """Set up the integration from a config entry."""
    # First of all: turning the calendar link off must drop its token even
    # when the reload that follows fails in its first refresh (Suunto down, a
    # new password needed) - else turning it on again brought the old link
    # back. Before the update listener, so a change of the token alone does
    # not reload. The view is registered here too, so a good link answers
    # "try again later" (503) instead of 404 while the start keeps failing.
    _sync_calendar_feed_token(hass, entry)
    async_register_calendar_feed_view(hass)

    # Only the revocable session key is used at runtime; no password is stored.
    client = SportsTrackerClient(
        async_get_clientsession(hass),
        entry.data[CONF_SESSION_KEY],
    )

    fast_minutes = entry.options.get(
        CONF_FAST_SCAN_INTERVAL, DEFAULT_FAST_SCAN_INTERVAL_MINUTES
    )
    daily_minutes = entry.options.get(
        CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL_MINUTES
    )

    fast = SuuntoActivityCoordinator(
        hass, entry, client, timedelta(minutes=fast_minutes)
    )
    daily = SuuntoDailyCoordinator(
        hass, entry, client, timedelta(minutes=daily_minutes)
    )
    # One record of how every data stream is doing, for both (health.py).
    fast.health = daily.health = StreamHealth()
    # Independent, so fetched side by side. Both are awaited to the end before
    # an error (auth, not ready) is passed on, so no refresh is left running
    # behind a failed setup.
    results = await asyncio.gather(
        fast.async_config_entry_first_refresh(),
        daily.async_config_entry_first_refresh(),
        return_exceptions=True,
    )
    for result in results:
        if isinstance(result, BaseException):
            raise result

    ai: SuuntoAiInsight | None = None
    weekly: SuuntoAiWeekly | None = None
    if ai_task_entity := entry.options.get(CONF_AI_TASK_ENTITY):
        language = entry.options.get(CONF_AI_LANGUAGE)
        ai = SuuntoAiInsight(
            hass,
            entry,
            daily,
            fast,
            ai_task_entity,
            entry.options.get(CONF_AI_CONTEXT),
            int(entry.options.get(CONF_AI_HOUR, DEFAULT_AI_HOUR)),
            language,
        )
        weekly = SuuntoAiWeekly(
            hass,
            entry,
            daily,
            fast,
            ai_task_entity,
            entry.options.get(CONF_AI_CONTEXT),
            entry.options.get(CONF_AI_WEEKLY_DAY, DEFAULT_AI_WEEKLY_DAY),
            int(entry.options.get(CONF_AI_WEEKLY_HOUR, DEFAULT_AI_WEEKLY_HOUR)),
            language,
        )

    entry.runtime_data = SuuntoAppRuntimeData(
        fast=fast, daily=daily, ai=ai, weekly=weekly
    )
    entry.async_on_unload(daily.async_cancel_held_events)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    for runner in (ai, weekly):
        if runner is not None:
            await runner.async_start()
            entry.async_on_unload(runner.async_stop)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # The "Suunto" tool set for conversation agents (llm_api.py).
    async_setup_llm_api(hass)
    return True


def _sync_calendar_feed_token(hass: HomeAssistant, entry: SuuntoAppConfigEntry) -> None:
    """The calendar feed's secret exists exactly while the option is on: made
    when it is turned on, dropped when it is turned off, so off and on again
    gives a new link and the old one stops working."""
    enabled = entry.options.get(CONF_CALENDAR_FEED_ENABLED, DEFAULT_CALENDAR_FEED_ENABLED)
    token = entry.data.get(CONF_CALENDAR_FEED_TOKEN)
    if enabled and not token:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_CALENDAR_FEED_TOKEN: new_token()}
        )
    elif not enabled and token:
        hass.config_entries.async_update_entry(
            entry,
            data={k: v for k, v in entry.data.items() if k != CONF_CALENDAR_FEED_TOKEN},
        )


async def async_unload_entry(
    hass: HomeAssistant, entry: SuuntoAppConfigEntry
) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    # The tool set is domain-wide: it goes with the last loaded account.
    remaining = [
        other
        for other in hass.config_entries.async_entries(DOMAIN)
        if other.entry_id != entry.entry_id and other.state is ConfigEntryState.LOADED
    ]
    if unloaded and not remaining:
        async_unload_llm_api(hass)
    return unloaded


async def async_remove_entry(
    hass: HomeAssistant, entry: SuuntoAppConfigEntry
) -> None:
    """Delete the entry's stored files when the integration is removed."""
    for key in (
        f"{DOMAIN}.history.{entry.entry_id}",
        f"{DOMAIN}.ai_insight.{entry.entry_id}",
        f"{DOMAIN}.ai_weekly.{entry.entry_id}",
    ):
        await Store(hass, 1, key).async_remove()
    ir.async_delete_issue(hass, DOMAIN, f"watch_not_synced_{entry.entry_id}")
    ir.async_delete_issue(hass, DOMAIN, f"sport_colors_unmatched_{entry.entry_id}")
    for stream in STREAMS:
        ir.async_delete_issue(hass, DOMAIN, f"stream_failing_{entry.entry_id}_{stream}")


async def _async_update_listener(
    hass: HomeAssistant, entry: SuuntoAppConfigEntry
) -> None:
    """Reload the entry when options change."""
    await hass.config_entries.async_reload(entry.entry_id)
