"""Repairs fix flows for the Suunto App (unofficial) integration.

One fixable issue, raised and cleared in coordinator.py
(`SuuntoDailyCoordinator._sport_colors`):

- **sport_colors_unmatched**: lines of the Sport colours option (Configure >
  General settings) that match no sport or have no colour. The fix shows the
  whole option as text, with the lines that do not work and the known sports
  above it; saving writes the entry's options (which reloads it, and the
  next refresh checks the lines again).

The other notices (watch not synced, a data stream failing) are raised with
`is_fixable=False` and never reach this.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig

from .const import CONF_SPORT_COLORS, DOMAIN


class SuuntoSportColorsRepairFlow(RepairsFlow):
    """Edit the Sport colours option straight from the Repairs notice."""

    def __init__(self, entry_id: str) -> None:
        self._entry_id = entry_id

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        # Home Assistant starts a fix flow with the issue's own data
        # ({"issue_id": ...}) as this step's input, so the form lives in a
        # step of its own: taking that input as the submitted form saved an
        # empty option without ever showing it.
        return await self.async_step_edit()

    async def async_step_edit(
        self, user_input: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return self.async_abort(reason="no_entry")
        if user_input is not None:
            text = str(user_input.get(CONF_SPORT_COLORS) or "").strip()
            ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)
            # Saving the options reloads the entry (the update listener);
            # its first refresh raises the notice again if a line still
            # matches nothing.
            self.hass.config_entries.async_update_entry(
                entry, options={**entry.options, CONF_SPORT_COLORS: text}
            )
            return self.async_create_entry(data={})
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, self.issue_id)
        placeholders = dict(issue.translation_placeholders or {}) if issue else {}
        for key in ("account", "lines", "sports"):
            placeholders.setdefault(key, "-")
        return self.async_show_form(
            step_id="edit",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_SPORT_COLORS,
                        description={
                            "suggested_value": entry.options.get(CONF_SPORT_COLORS)
                        },
                    ): TextSelector(TextSelectorConfig(multiline=True))
                }
            ),
            description_placeholders=placeholders,
        )


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    """Only `sport_colors_unmatched` is fixable."""
    return SuuntoSportColorsRepairFlow((data or {}).get("entry_id", ""))
