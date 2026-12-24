"""Home Assistant setup and LLM tools platform tests.

Requires Home Assistant to be installed; auto-skips otherwise, so the normal
unit run is unaffected. Catches the class of bug that plain unit tests miss:
import-time errors against the real HA API, runtime failures in
``async_setup_entry``, and drift from what HA's ``llm`` integration expects
of a tools platform (``async_get_tools``, domain-prefixed tool names, the
``integration`` tag, and ``ToolResult`` returns).
"""
from __future__ import annotations

import pytest

pytest.importorskip("homeassistant")

from homeassistant.components.llm import LLMTools  # noqa: E402
from homeassistant.config_entries import ConfigEntryState, ConfigFlow  # noqa: E402
from homeassistant.helpers import llm as ha_llm  # noqa: E402

import custom_components.esphome_mcp_bridge as integration  # noqa: E402
import custom_components.esphome_mcp_bridge.llm as bridge  # noqa: E402
from custom_components.esphome_mcp_bridge.config_flow import (  # noqa: E402
    ESPHomeMCPBridgeConfigFlow,
)
from custom_components.esphome_mcp_bridge.const import (  # noqa: E402
    CONF_ALLOW_EXTRA_FILES,
    DOMAIN,
)

CTX = ha_llm.LLMContext(
    platform="test", context=None, language=None, assistant=None, device_id=None
)


class FakeMcpEntry:
    def __init__(self, slug: str, state=ConfigEntryState.LOADED) -> None:
        self.data = {"slug": slug, "url": "http://127.0.0.1:1234/api/mcp"}
        self.state = state


class FakeConfigEntries:
    def __init__(self, loaded: bool, mcp_entries: list) -> None:
        self._loaded = loaded
        self._mcp_entries = mcp_entries

    def async_loaded_entries(self, domain):
        return [object()] if self._loaded and domain == DOMAIN else []

    def async_entries(self, domain):
        return self._mcp_entries if domain == "mcp" else []


class FakeHass:
    """Minimal hass stand-in. A plain class (unlike SimpleNamespace, which
    defines __eq__ and is therefore unhashable) works with HA's lru_cache."""

    def __init__(self, loaded: bool = True, mcp_entries: list | None = None) -> None:
        self.data: dict = {}
        self.config_entries = FakeConfigEntries(loaded, mcp_entries or [])


@pytest.fixture(autouse=True)
def issues(monkeypatch):
    """Record Repairs issue calls instead of touching a real issue registry."""
    calls: dict[str, list] = {"created": [], "deleted": []}
    monkeypatch.setattr(
        integration.ir,
        "async_create_issue",
        lambda hass, domain, issue_id, **kw: calls["created"].append((issue_id, kw)),
    )
    monkeypatch.setattr(
        integration.ir,
        "async_delete_issue",
        lambda hass, domain, issue_id: calls["deleted"].append(issue_id),
    )
    return calls


class FakeEntry:
    """Minimal ConfigEntry stand-in modelling the surface async_setup_entry
    touches: data/options dicts, on-unload registration, and update-listener
    registration (which on a real entry returns an unsubscribe callable)."""

    def __init__(self, data: dict | None = None, options: dict | None = None) -> None:
        self.data: dict = data or {}
        self.options: dict = options or {}
        self.on_unload: list = []
        self.update_listeners: list = []

    def async_on_unload(self, func) -> None:
        self.on_unload.append(func)

    def add_update_listener(self, listener):
        self.update_listeners.append(listener)

        def _remove() -> None:
            self.update_listeners.remove(listener)

        return _remove


def test_config_flow_is_registered_for_domain() -> None:
    assert issubclass(ESPHomeMCPBridgeConfigFlow, ConfigFlow)
    assert hasattr(ESPHomeMCPBridgeConfigFlow, "async_step_user")


async def test_setup_entry_registers_no_api() -> None:
    """Setup must not register an LLM API of its own; the tools reach agents
    through the llm platform instead."""
    hass = FakeHass()
    entry = FakeEntry()

    assert await integration.async_setup_entry(hass, entry) is True
    assert ha_llm.async_get_apis(hass) == []
    assert await integration.async_unload_entry(hass, entry) is True


async def test_setup_caches_extra_files_option() -> None:
    """The extra-file-access option is cached into hass.data for the file tools,
    defaulting off and overridable via options."""
    hass = FakeHass()
    await integration.async_setup_entry(hass, FakeEntry())
    assert hass.data[DOMAIN]["allow_extra_files"] is False

    hass_on = FakeHass()
    await integration.async_setup_entry(
        hass_on, FakeEntry(options={CONF_ALLOW_EXTRA_FILES: True})
    )
    assert hass_on.data[DOMAIN]["allow_extra_files"] is True


def test_platform_serves_only_the_home_assistant_api() -> None:
    hass = FakeHass()
    result = bridge.async_get_tools(hass, CTX, ha_llm.LLM_API_HOME_ASSISTANT)
    assert isinstance(result, LLMTools)
    assert len(result.tools) == 14
    assert result.prompt and bridge.JOB_STATUS_TOOL in result.prompt

    assert bridge.async_get_tools(hass, CTX, ha_llm.LLM_API_ASSIST) is None
    assert bridge.async_get_tools(hass, CTX, "something_else") is None


def test_platform_offers_nothing_without_a_loaded_entry() -> None:
    hass = FakeHass(loaded=False)
    assert bridge.async_get_tools(hass, CTX, ha_llm.LLM_API_HOME_ASSISTANT) is None


def test_platform_prompt_mentions_extra_files_only_when_enabled() -> None:
    hass = FakeHass()
    off = bridge.async_get_tools(hass, CTX, ha_llm.LLM_API_HOME_ASSISTANT)
    hass.data[DOMAIN] = {"allow_extra_files": True}
    on = bridge.async_get_tools(hass, CTX, ha_llm.LLM_API_HOME_ASSISTANT)
    assert "Extra file access is enabled" not in off.prompt
    assert "Extra file access is enabled" in on.prompt


def test_tools_meet_platform_requirements() -> None:
    """Every tool is prefixed with the domain, tagged with the integration and
    titled, so HA's llm integration reports no issues for it."""
    result = bridge.async_get_tools(FakeHass(), CTX, ha_llm.LLM_API_HOME_ASSISTANT)
    names = [tool.name for tool in result.tools]
    assert len(set(names)) == len(names)
    for tool in result.tools:
        assert tool.name.startswith(f"{DOMAIN}__"), tool.name
        assert tool.integration == DOMAIN
        assert tool.title
        assert isinstance(tool.annotations, ha_llm.ToolAnnotations)


def test_annotations_mark_reads_and_flashes() -> None:
    assert bridge.ReadYamlTool.annotations.read_only is True
    assert bridge.ListDevicesTool.annotations.destructive is False
    for tool in (bridge.UploadTool, bridge.RunTool):
        assert tool.annotations.read_only is False
        assert tool.annotations.destructive is True
        assert tool.annotations.open_world is True
    for tool in (bridge.WriteYamlTool, bridge.PatchYamlTool, bridge.CreateConfigTool):
        assert tool.annotations.read_only is False


async def test_invalid_arguments_are_a_tool_error() -> None:
    """Schema validation applies to every tool, and failures set error=True."""
    tool = bridge.ReadYamlTool()
    result = await tool.async_call(
        FakeHass(), ha_llm.ToolInput(tool_name=tool.name, tool_args={}), CTX
    )
    assert isinstance(result, ha_llm.ToolResult)
    assert result.error is True
    assert result.data["error"].startswith("Invalid arguments")


async def test_guard_rejection_is_a_tool_error() -> None:
    tool = bridge.ReadYamlTool()
    result = await tool.async_call(
        FakeHass(),
        ha_llm.ToolInput(tool_name=tool.name, tool_args={"filename": "secrets.yaml"}),
        CTX,
    )
    assert result.error is True
    assert "not permitted" in result.data["error"]


async def test_job_status_of_a_failed_job_is_not_a_tool_error() -> None:
    """Polling succeeded even when the job it reports on failed."""
    hass = FakeHass()
    job = bridge._job_registry(hass).create("compile", "x.yaml", None)
    job.status = "error"
    job.error = "boom"
    tool = bridge.JobStatusTool()
    result = await tool.async_call(
        hass, ha_llm.ToolInput(tool_name=tool.name, tool_args={"job_id": job.id}), CTX
    )
    assert result.error is False
    assert result.data["error"] == "boom"


# ---- Device Builder MCP overlap (deprecation) ----------------------------------
DEPRECATED = {
    bridge.LIST_DEVICES_TOOL,
    bridge.READ_YAML_TOOL,
    bridge.CREATE_CONFIG_TOOL,
    bridge.WRITE_YAML_TOOL,
    bridge.PATCH_YAML_TOOL,
    bridge.ADD_SECRET_TOOL,
    bridge.VALIDATE_TOOL,
    bridge.COMPILE_TOOL,
    bridge.RUN_TOOL,
}


def test_overlapping_tools_are_marked_deprecated() -> None:
    result = bridge.async_get_tools(FakeHass(), CTX, ha_llm.LLM_API_HOME_ASSISTANT)
    for tool in result.tools:
        marked = tool.description.startswith("DEPRECATED:")
        assert marked == (tool.name in DEPRECATED), tool.name
    assert set(bridge.DEVICE_BUILDER_REPLACEMENTS) == DEPRECATED


def test_device_builder_prompt_keeps_only_bridge_only_tools() -> None:
    """While Device Builder's MCP is set up, agents keep logs (its get_logs lacks
    background capture and search) but are steered off patch_yaml."""
    prompt = bridge._DEVICE_BUILDER_PROMPT
    assert bridge.LOGS_TOOL in prompt
    assert bridge.PATCH_YAML_TOOL not in prompt
    assert bridge.LOGS_TOOL not in bridge.DEVICE_BUILDER_REPLACEMENTS


def test_device_builder_entries_match_esphome_slugs_only() -> None:
    hass = FakeHass(
        mcp_entries=[
            FakeMcpEntry("5c53de3b_esphome"),
            FakeMcpEntry("5c53de3b_esphome-beta"),
            FakeMcpEntry("core_other_server"),
        ]
    )
    assert len(bridge.device_builder_mcp_entries(hass)) == 2


def test_prompt_steers_to_device_builder_only_while_it_is_loaded() -> None:
    marker = "Device Builder's own MCP tools are also set up"
    none = FakeHass()
    loaded = FakeHass(mcp_entries=[FakeMcpEntry("5c53de3b_esphome")])
    failed = FakeHass(
        mcp_entries=[FakeMcpEntry("5c53de3b_esphome", ConfigEntryState.SETUP_ERROR)]
    )
    api = ha_llm.LLM_API_HOME_ASSISTANT
    assert marker not in bridge.async_get_tools(none, CTX, api).prompt
    assert marker in bridge.async_get_tools(loaded, CTX, api).prompt
    assert marker not in bridge.async_get_tools(failed, CTX, api).prompt


async def test_setup_raises_overlap_issue_when_device_builder_mcp_exists(issues) -> None:
    hass = FakeHass(mcp_entries=[FakeMcpEntry("5c53de3b_esphome")])
    await integration.async_setup_entry(hass, FakeEntry())
    assert [issue_id for issue_id, _ in issues["created"]] == [
        integration.ISSUE_DEVICE_BUILDER_OVERLAP
    ]
    assert issues["created"][0][1]["translation_key"] == (
        integration.ISSUE_DEVICE_BUILDER_OVERLAP
    )


async def test_setup_clears_overlap_issue_without_device_builder_mcp(issues) -> None:
    await integration.async_setup_entry(FakeHass(), FakeEntry())
    assert issues["created"] == []
    assert issues["deleted"] == [integration.ISSUE_DEVICE_BUILDER_OVERLAP]
