"""ESPHome MCP Bridge integration.

Provides ESPHome development tools to AI agents reaching Home Assistant through
the MCP server. The tools live in the ``llm`` tools platform (``llm.py``), which
Home Assistant's ``llm`` integration loads on its own and serves through the
built-in, admin-only "Home Assistant" LLM API. Setup caches options and raises
a Repairs issue for the deprecated tools once Device Builder's MCP is set up.
"""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import (
    CONF_ALLOW_EXTRA_FILES,
    DEFAULT_ALLOW_EXTRA_FILES,
    DOMAIN,
)
from .llm import device_builder_mcp_entries

ISSUE_DEVICE_BUILDER_OVERLAP = "device_builder_mcp_overlap"


def _store_options(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Cache the entry's effective options into hass.data for the file tools.

    Options take precedence over the value captured at install time (data), so
    changes made through the options flow apply without a restart.
    """
    allow_extra = entry.options.get(
        CONF_ALLOW_EXTRA_FILES,
        entry.data.get(CONF_ALLOW_EXTRA_FILES, DEFAULT_ALLOW_EXTRA_FILES),
    )
    hass.data.setdefault(DOMAIN, {})["allow_extra_files"] = bool(allow_extra)


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Apply option changes live (the file tools read this on each call)."""
    _store_options(hass, entry)


def _update_overlap_issue(hass: HomeAssistant) -> None:
    """Flag the deprecated tools once Device Builder's MCP server is set up."""
    if device_builder_mcp_entries(hass):
        ir.async_create_issue(
            hass,
            DOMAIN,
            ISSUE_DEVICE_BUILDER_OVERLAP,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_DEVICE_BUILDER_OVERLAP,
            learn_more_url=(
                "https://github.com/jrigling/esphome-mcp-integration"
                "#device-builder-mcp"
            ),
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_DEVICE_BUILDER_OVERLAP)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up ESPHome MCP Bridge from a config entry."""
    hass.data.setdefault(DOMAIN, {})
    _store_options(hass, entry)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    _update_overlap_issue(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry.

    The tools platform stops offering tools once no entry is loaded.
    """
    return True
