"""ESPHome MCP Bridge: LLM tools platform.

Home Assistant loads this module as the integration's LLM tools platform and
calls :func:`async_get_tools`, which adds the ESPHome tools to the built-in,
admin-only "Home Assistant" LLM API. That exposes a full ESPHome development
cycle to AI agents connecting through Home Assistant's MCP server:

  discover add-ons -> inventory devices -> read / create / write YAML ->
  validate -> compile -> upload (flash) / run -> stream logs -> clean

File operations (read/create/write) act directly on ``/config/esphome`` for
reliability. Build operations talk to the ESPHome dashboard / Device Builder
add-on (stable, beta, or dev) via the ``esphome_mcp_client`` library.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import stat
import tempfile
import time
from collections.abc import Callable
from typing import Any

import aiohttp
import voluptuous as vol
import yaml
from homeassistant.components import zeroconf
from homeassistant.components.llm import LLMTools
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import llm
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from esphome_mcp_client import (
    LOG_LEVELS,
    DashboardClient,
    DashboardTarget,
    DeviceLogError,
    ESPHomeMCPError,
    LogFilter,
    SupervisorClient,
    WsClient,
    WsUnavailableError,
    async_stream_device_logs,
)
from esphome_mcp_client.output import clean_output, trim_build_output, trim_validate_output

try:  # HA 2026.12+: reach the Supervisor the way Core does, over its Unix socket
    from homeassistant.components.hassio.handler import get_supervisor_connection
except ImportError:  # HA 2026.11: Core itself still uses TCP + SUPERVISOR_TOKEN
    get_supervisor_connection = None

from .const import (
    ALLOWED_EXTENSIONS,
    BLOCKED_FILES,
    DEFAULT_ALLOW_EXTRA_FILES,
    DOMAIN,
    ESPHOME_CONFIG_DIR,
    SECRET_KEY_PATTERN,
    SECRETS_FILE,
)
from .jobs import MAX_OUTPUT_LINES as MAX_JOB_OUTPUT_LINES
from .jobs import Job, JobRegistry

_LOGGER = logging.getLogger(__name__)

# Reusable schema fragment: every build/inventory tool accepts an optional
# add-on slug so the agent can target stable vs. beta vs. dev explicitly.
_ADDON_SLUG = vol.Optional("addon_slug")

# Proxies in front of Home Assistant (Nabu Casa, reverse proxies) cut off
# requests at roughly 45 s with a 502, so a call that waits must stay under it.
SYNC_LOG_MAX_SECONDS = 30
JOB_STATUS_MAX_WAIT = 30
JOB_STOP_GRACE_SECONDS = 5
BACKGROUND_LOG_MAX_SECONDS = 600
DEFAULT_LOG_LINES = 500
MAX_LOG_LINES = 5000
MAX_LOG_CONTEXT = 20


def _tool_name(short: str) -> str:
    """Tools served through the platform must carry the domain prefix."""
    return f"{DOMAIN}__{short}"


LIST_ADDONS_TOOL = _tool_name("list_addons")
LIST_DEVICES_TOOL = _tool_name("list_devices")
READ_YAML_TOOL = _tool_name("read_yaml")
CREATE_CONFIG_TOOL = _tool_name("create_config")
WRITE_YAML_TOOL = _tool_name("write_yaml")
PATCH_YAML_TOOL = _tool_name("patch_yaml")
ADD_SECRET_TOOL = _tool_name("add_secret")
VALIDATE_TOOL = _tool_name("validate")
COMPILE_TOOL = _tool_name("compile")
CLEAN_TOOL = _tool_name("clean")
UPLOAD_TOOL = _tool_name("upload")
RUN_TOOL = _tool_name("run")
LOGS_TOOL = _tool_name("logs")
JOB_STATUS_TOOL = _tool_name("job_status")

# Bridge tools that ESPHome Device Builder's built-in MCP server also provides,
# mapped to the Device Builder tool that replaces each. They're deprecated and
# will be removed once Device Builder's tools are safe to switch to (issue #14).
DEVICE_BUILDER_REPLACEMENTS = {
    LIST_DEVICES_TOOL: "list_devices",
    READ_YAML_TOOL: "get_config",
    CREATE_CONFIG_TOOL: "create_device",
    WRITE_YAML_TOOL: "update_config",
    PATCH_YAML_TOOL: "edit_config",
    ADD_SECRET_TOOL: "set_secret",
    VALIDATE_TOOL: "validate_config",
    COMPILE_TOOL: "compile",
    RUN_TOOL: "install",
}


def _deprecated(tool_name: str) -> str:
    """Description prefix for a tool that Device Builder's MCP server replaces."""
    return (
        "DEPRECATED: ESPHome Device Builder's own MCP tools include "
        f"'{DEVICE_BUILDER_REPLACEMENTS[tool_name]}'; prefer it when available. "
    )


def device_builder_mcp_entries(hass: HomeAssistant) -> list[Any]:
    """HA ``mcp`` config entries connected to an ESPHome add-on's MCP server.

    Supervisor discovery stores the announcing add-on's slug in the entry.
    """
    return [
        entry
        for entry in hass.config_entries.async_entries("mcp")
        if "esphome" in str(entry.data.get("slug", "")).lower()
    ]


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #
def _sanitize_filename(filename: str, *, allow_subdirs: bool = False) -> str:
    """Reject path traversal and return the safe relative path.

    Any ``..`` sequence, absolute path, or backslash is treated as hostile
    rather than silently stripped, so a caller can never escape
    ``/config/esphome``. By default a directory separator is also rejected
    (bare filename only); when ``allow_subdirs`` is set, relative subpaths such
    as ``components/my_component/sensor.h`` are permitted but still cannot
    traverse out of the config directory.
    """
    if not filename or "\\" in filename or filename.startswith("/"):
        raise ValueError(f"Invalid filename: {filename!r}")
    parts = filename.split("/")
    if ".." in parts or "" in parts or "." in parts:
        raise ValueError(f"Invalid filename: {filename!r}")
    if not allow_subdirs and len(parts) > 1:
        raise ValueError(
            f"Invalid filename: {filename!r} (subdirectory paths require "
            "enabling extra file access in the integration options)."
        )
    return filename


def _guard(
    filename: str, *, require_yaml: bool = False, allow_extra: bool = False
) -> str:
    """Sanitize, then block secrets and (optionally) non-YAML files.

    ``allow_extra`` (driven by the integration option) relaxes two
    restrictions for the file tools: it permits relative subdirectory paths and
    lifts the ``.yaml``/``.yml`` requirement. Build tools never pass it - a
    configuration to validate/compile/flash is always a top-level YAML file.
    secrets.yaml is blocked (by basename, at any depth) regardless.
    """
    safe = _sanitize_filename(filename, allow_subdirs=allow_extra)
    if os.path.basename(safe) in BLOCKED_FILES:
        raise ValueError(f"Access to '{os.path.basename(safe)}' is not permitted.")
    if require_yaml and not allow_extra and not safe.endswith(ALLOWED_EXTENSIONS):
        raise ValueError("Only .yaml or .yml files are allowed.")
    return safe


def _allow_extra_files(hass: HomeAssistant) -> bool:
    """Read the current 'extra file access' option from integration state."""
    return bool(
        hass.data.get(DOMAIN, {}).get("allow_extra_files", DEFAULT_ALLOW_EXTRA_FILES)
    )


def _read_file(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _write_file(path: str, content: str) -> None:
    # Swap the new content in atomically so a failed write can't truncate the
    # original. Resolve symlinks first so the link's target is updated (as a
    # plain open() would) rather than the link being replaced by a file.
    target = os.path.realpath(path)
    # Create parent directories so writes into a (new) subdirectory such as
    # components/my_component/ succeed; the dir is already inside the config dir.
    parent = os.path.dirname(target)
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=parent, prefix=f".{os.path.basename(target)}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        try:
            mode = stat.S_IMODE(os.stat(target).st_mode)
        except FileNotFoundError:
            mode = 0o644
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


class _SecretKeyExists(Exception):
    """Raised when an insert-only secret write hits an existing key."""


def _insert_secret(path: str, key: str, value: str) -> None:
    """Insert ``key: value`` into secrets.yaml. Never overwrites; never reads
    values back out. Raises :class:`_SecretKeyExists` if the key is present."""
    content = ""
    existing: dict = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            content = fh.read()
        try:
            parsed = yaml.safe_load(content)
        except yaml.YAMLError as err:
            raise ValueError(f"secrets.yaml could not be parsed: {err}") from err
        if isinstance(parsed, dict):
            existing = parsed
        elif parsed is not None:
            raise ValueError("secrets.yaml is not a mapping of key: value")
    if key in existing:
        raise _SecretKeyExists(key)
    # json.dumps yields a YAML-safe double-quoted scalar (handles spaces/specials).
    prefix = "" if content == "" or content.endswith("\n") else "\n"
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(f"{prefix}{key}: {json.dumps(value)}\n")


class _PatchNotFound(Exception):
    """A patch's old_string did not match anywhere in the file."""

    def __init__(self, index: int, old_string: str) -> None:
        self.index = index
        self.old_string = old_string
        super().__init__(f"patch {index}: old_string not found")


class _PatchAmbiguous(Exception):
    """A patch's old_string matched more than once."""

    def __init__(self, index: int, old_string: str, count: int) -> None:
        self.index = index
        self.old_string = old_string
        self.count = count
        super().__init__(f"patch {index}: old_string matched {count} times")


def _apply_patches(content: str, patches: list[dict[str, str]]) -> str:
    """Apply each {old_string, new_string} patch in order, in memory.

    Raises ValueError for an empty old_string, _PatchNotFound if a patch's
    old_string has zero matches, _PatchAmbiguous if it has more than one.
    Patches apply sequentially against the running result, so a later patch
    may target text introduced by an earlier one. "Exactly once" counts
    non-overlapping occurrences (str.count/str.replace semantics), so a
    self-overlapping old_string (e.g. "aa" within "aaa") can undercount.
    Returns the fully-patched string; never writes anything (that's the
    caller's job, once, after every patch has succeeded) - this is what
    makes the write atomic.
    """
    result = content
    for index, patch in enumerate(patches):
        old = patch["old_string"]
        new = patch["new_string"]
        if old == "":
            raise ValueError(f"patch {index}: old_string must not be empty")
        count = result.count(old)
        if count == 0:
            raise _PatchNotFound(index, old)
        if count > 1:
            raise _PatchAmbiguous(index, old, count)
        result = result.replace(old, new, 1)
    return result


def _user_id(llm_context: llm.LLMContext) -> str | None:
    """The HA user invoking the tool; ingress sessions are minted as this user."""
    context = llm_context.context
    return context.user_id if context is not None else None


def _supervisor(hass: HomeAssistant) -> tuple[SupervisorClient, aiohttp.ClientSession]:
    """A Supervisor client on Core's own transport, and the session it uses.

    HA 2026.12+ reaches the Supervisor over a Unix socket that identifies Core,
    so no token is sent. Core's token used over TCP instead raises a Repairs
    issue and stops working in HA 2027.6. Traffic through the Supervisor's
    ingress proxy must use the returned session too. HA 2026.11 has no socket
    helper, and Core itself still uses TCP + ``SUPERVISOR_TOKEN`` there.

    The token is read from the environment on every call and never stored.
    """
    if get_supervisor_connection is not None:
        conn = get_supervisor_connection(hass)
        if conn.unix_socket is not None or os.environ.get("SUPERVISOR_TOKEN"):
            client = SupervisorClient(
                conn.session, base_url=str(conn.base_url), auth_headers=conn.auth_headers
            )
            return client, conn.session
    else:
        token = os.environ.get("SUPERVISOR_TOKEN")
        if token:
            session = async_get_clientsession(hass)
            return SupervisorClient(session, token), session
    raise ESPHomeMCPError(
        "Cannot reach the Supervisor (no SUPERVISOR_SOCKET or SUPERVISOR_TOKEN) - "
        "is Home Assistant running under the Supervisor?"
    )


async def _async_connection(
    hass: HomeAssistant, slug: str | None, user_id: str | None
):
    """Resolve the add-on and open a dashboard connection (base URL + auth).

    Shared by :func:`_async_dashboard` (legacy REST + WS spawn) and
    :func:`_async_build_client` (the multiplexed ``/ws`` API); both talk to the
    same add-on over the same Supervisor-ingress connection. The Supervisor
    requires the ingress session to belong to an active admin user, so it is
    minted as ``user_id`` (the caller) rather than any ambient identity.

    A proxied target is reached through the Supervisor's session; a direct one
    (a classic dashboard without ingress) through HA's ordinary session.
    """
    supervisor, supervisor_session = _supervisor(hass)
    if not slug:
        slug = await supervisor.async_default_slug()

    # The target (base URL + ingress token) is stable, so cache it; the ingress
    # session it carries is not, so mint a fresh one per call in
    # open_dashboard_connection.
    cache: dict[str, DashboardTarget] = hass.data.setdefault(DOMAIN, {}).setdefault(
        "dashboard_target_cache", {}
    )
    target = cache.get(slug)
    if target is None:
        target = await supervisor.async_dashboard_target(slug)
        cache[slug] = target
    conn = await supervisor.open_dashboard_connection(target, user_id)
    if target.ingress_token is not None:
        return supervisor_session, conn, slug
    return async_get_clientsession(hass), conn, slug


async def _async_dashboard(
    hass: HomeAssistant, slug: str | None, user_id: str | None
) -> tuple[DashboardClient, str]:
    """Legacy dashboard client (REST inventory/config + WS spawn) for an add-on."""
    session, conn, slug = await _async_connection(hass, slug, user_id)
    return DashboardClient(session, conn.base_url, headers=conn.headers), slug


class _BuildClient:
    """Runs a build/stream op on the Device Builder ``/ws`` API, falling back to
    the legacy WS spawn endpoints for a classic dashboard that lacks ``/ws``.

    Exposes the same method names/signatures as both underlying clients, so the
    build tools and background jobs can dispatch by name unchanged.
    """

    def __init__(self, ws: WsClient, legacy: DashboardClient) -> None:
        self._ws = ws
        self._legacy = legacy

    async def _dispatch(self, method: str, *args: Any, **kwargs: Any):
        try:
            return await getattr(self._ws, method)(*args, **kwargs)
        except WsUnavailableError:
            # Classic dashboard: /ws isn't there. The failure happens at connect
            # time (before any output), so retrying on legacy can't duplicate.
            return await getattr(self._legacy, method)(*args, **kwargs)

    async def compile(self, *args: Any, **kwargs: Any):
        return await self._dispatch("compile", *args, **kwargs)

    async def upload(self, *args: Any, **kwargs: Any):
        return await self._dispatch("upload", *args, **kwargs)

    async def clean(self, *args: Any, **kwargs: Any):
        return await self._dispatch("clean", *args, **kwargs)

    async def run(self, *args: Any, **kwargs: Any):
        return await self._dispatch("run", *args, **kwargs)

    async def validate(self, *args: Any, **kwargs: Any):
        return await self._dispatch("validate", *args, **kwargs)

    async def logs(self, *args: Any, **kwargs: Any):
        return await self._dispatch("logs", *args, **kwargs)


async def _async_build_client(
    hass: HomeAssistant, slug: str | None, user_id: str | None
) -> tuple[_BuildClient, str]:
    """Build/stream client for an add-on: /ws primary, legacy spawn fallback."""
    session, conn, slug = await _async_connection(hass, slug, user_id)
    ws = WsClient(session, conn.base_url, headers=conn.headers)
    legacy = DashboardClient(session, conn.base_url, headers=conn.headers)
    return _BuildClient(ws, legacy), slug


# Commands whose output is trimmed (unless verbose), and how.
_VALIDATE_KINDS = {"validate"}
_BUILD_KINDS = {"compile", "upload", "run", "clean"}
_VERBOSE = vol.Optional("verbose", default=False)


def _trimmed_output(
    kind: str, lines: list[str], exit_code: int | None, verbose: bool
) -> tuple[str, int]:
    """Output text for a command plus the number of lines left out.

    ANSI codes are always stripped; ``verbose`` keeps every line.
    """
    if verbose:
        trimmed = clean_output(lines)
    elif kind in _VALIDATE_KINDS:
        trimmed = trim_validate_output(lines)
    else:
        trimmed = trim_build_output(lines, failed=exit_code not in (0, None))
    return trimmed.output, trimmed.omitted


def _omitted_note(omitted: int) -> str:
    return (
        f"{omitted} lines of progress/config output were left out; pass "
        "verbose=true for the full output."
    )


def _result_to_dict(
    slug: str,
    configuration: str,
    result: Any,
    *,
    kind: str | None = None,
    verbose: bool = False,
) -> dict[str, Any]:
    """Normalize a CommandResult into a JSON-serializable tool response.

    With ``kind`` (a validate or build command) the output is trimmed to the
    meaningful lines unless ``verbose``.
    """
    response = {
        "addon_slug": slug,
        "configuration": configuration,
        "success": result.success,
        "exit_code": result.exit_code,
        "truncated": result.truncated,
        "output": result.output,
    }
    if kind is not None:
        output, omitted = _trimmed_output(kind, result.lines, result.exit_code, verbose)
        response["output"] = output
        response["omitted_lines"] = omitted
        if omitted:
            response["note"] = _omitted_note(omitted)
    return response


def _esphome_credentials(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Connection params for devices adopted by HA's ESPHome integration.

    Used to stream logs straight from the device's native API, which works
    regardless of whether the add-on runs the classic dashboard or the Device
    Builder. Encryption keys/passwords are used in-memory only and never
    returned to the caller.
    """
    creds: list[dict[str, Any]] = []
    for entry in hass.config_entries.async_entries("esphome"):
        data = entry.data
        creds.append(
            {
                "host": data.get("host"),
                "port": data.get("port") or 6053,
                "noise_psk": data.get("noise_psk"),
                "password": data.get("password"),
                "device_name": data.get("device_name"),
            }
        )
    return creds


def _match_device(
    creds: list[dict[str, Any]], *, name: str | None, address: str | None
) -> dict[str, Any] | None:
    """Pick the adopted-device entry matching a host (preferred) or device name."""
    if address:
        for cred in creds:
            if cred["host"] == address:
                return cred
    if name:
        for cred in creds:
            if cred["device_name"] == name:
                return cred
    return None


def _job_registry(hass: HomeAssistant) -> JobRegistry:
    return hass.data.setdefault(DOMAIN, {}).setdefault("jobs", JobRegistry())


async def _run_job(
    hass: HomeAssistant,
    job: Job,
    method: str,
    configuration: str,
    addon_slug: str | None,
    user_id: str | None,
    extra: dict[str, Any],
) -> None:
    """Background driver: run a build command, streaming lines into the job."""
    try:
        client, _ = await _async_build_client(hass, addon_slug, user_id)
        result = await getattr(client, method)(
            configuration, on_line=job.lines.append, **extra
        )
        job.exit_code = result.exit_code
        job.truncated = result.truncated
        job.status = "done"
    except ESPHomeMCPError as err:
        job.status = "error"
        job.error = str(err)
    finally:
        job.finished_at = time.time()


def _start_background_job(
    hass: HomeAssistant,
    kind: str,
    method: str,
    configuration: str,
    addon_slug: str | None,
    user_id: str | None,
    extra: dict[str, Any],
) -> dict[str, Any]:
    """Create a job, launch it as an HA background task, return its initial state."""
    job = _job_registry(hass).create(kind, configuration, addon_slug)
    hass.async_create_background_task(
        _run_job(hass, job, method, configuration, addon_slug, user_id, extra),
        name=f"esphome_mcp_bridge_{kind}_{job.id}",
    )
    response = job.to_dict()
    response["note"] = (
        f"Started in the background. Poll {JOB_STATUS_TOOL} with this job_id "
        "(optionally with wait_seconds) until status is 'done' or 'error'."
    )
    return response


# --------------------------------------------------------------------------- #
# Tool base
# --------------------------------------------------------------------------- #
class _Tool(llm.Tool):
    """Base for every bridge tool.

    HA does not validate ``tool_args`` against ``parameters``, so this does it
    to apply defaults, ranges and coercion before :meth:`_async_run`. A dict
    result with an ``error`` is reported as a failed call (MCP ``isError``).
    """

    integration = DOMAIN

    async def async_call(
        self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext
    ) -> llm.ToolResult:
        try:
            args = self.parameters(tool_input.tool_args)
        except vol.Invalid as err:
            return llm.ToolResult(data={"error": f"Invalid arguments: {err}"}, error=True)
        result = await self._async_run(hass, args, llm_context)
        if isinstance(result, llm.ToolResult):
            return result
        return llm.ToolResult(data=result, error=result.get("error") is not None)

    async def _async_run(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: llm.LLMContext
    ) -> dict[str, Any] | llm.ToolResult:
        raise NotImplementedError


# --------------------------------------------------------------------------- #
# Discovery / inventory tools
# --------------------------------------------------------------------------- #
class ListAddonsTool(_Tool):
    """Discover which ESPHome add-ons are installed (stable/beta/dev)."""

    name = LIST_ADDONS_TOOL
    title = "List ESPHome add-ons"
    annotations = llm.ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    description = (
        "List the installed ESPHome dashboard add-ons (stable, beta, dev), with "
        "their slug, version, and running state, plus which one is used by "
        "default. Use the returned slug as 'addon_slug' on other tools to target "
        "a specific channel."
    )
    parameters = vol.Schema({})

    async def _async_run(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: llm.LLMContext
    ) -> dict[str, Any]:
        try:
            supervisor, _ = _supervisor(hass)
            addons = await supervisor.list_esphome_addons()
            default = await supervisor.async_default_slug() if addons else None
        except ESPHomeMCPError as err:
            return {"error": str(err)}
        return {
            "default_slug": default,
            "addons": [
                {
                    "slug": a.slug,
                    "name": a.name,
                    "version": a.version,
                    "version_latest": a.version_latest,
                    "state": a.state,
                    "update_available": a.update_available,
                }
                for a in addons
            ],
        }


class ListDevicesTool(_Tool):
    """Inventory configured ESPHome devices with online status and versions."""

    name = LIST_DEVICES_TOOL
    title = "List ESPHome devices"
    annotations = llm.ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    description = _deprecated(LIST_DEVICES_TOOL) + (
        "List configured ESPHome devices: name, configuration filename, ESPHome "
        "version, target platform, loaded integrations, network address, and "
        "whether the device is currently online. Use this to take inventory "
        "before editing or debugging."
    )
    parameters = vol.Schema({_ADDON_SLUG: str})

    async def _async_run(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: llm.LLMContext
    ) -> dict[str, Any]:
        try:
            client, slug = await _async_dashboard(
                hass, args.get("addon_slug"), _user_id(llm_context)
            )
            devices = await client.inventory()
        except ESPHomeMCPError as err:
            return {"error": str(err)}
        return {"addon_slug": slug, "devices": devices}


# --------------------------------------------------------------------------- #
# Configuration file tools (filesystem)
# --------------------------------------------------------------------------- #
class ReadYamlTool(_Tool):
    """Read an ESPHome YAML configuration file."""

    name = READ_YAML_TOOL
    title = "Read ESPHome file"
    annotations = llm.ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    description = _deprecated(READ_YAML_TOOL) + (
        "Read a file from /config/esphome (typically an ESPHome YAML config) to "
        "inspect it. Still the tool for non-YAML files. With extra file access enabled, non-YAML files and "
        "subdirectory paths (e.g. components/my_component/sensor.h) also work."
    )
    parameters = vol.Schema({vol.Required("filename"): str})

    async def _async_run(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: llm.LLMContext
    ) -> dict[str, Any]:
        try:
            filename = _guard(
                args["filename"],
                allow_extra=_allow_extra_files(hass),
            )
        except ValueError as err:
            return {"error": str(err)}
        path = os.path.join(ESPHOME_CONFIG_DIR, filename)
        try:
            content = await hass.async_add_executor_job(_read_file, path)
        except FileNotFoundError:
            return {"error": f"File '{filename}' not found in {ESPHOME_CONFIG_DIR}."}
        except OSError as err:
            return {"error": str(err)}
        return {"filename": filename, "content": content}


class CreateConfigTool(_Tool):
    """Create a NEW ESPHome configuration file (fails if it already exists)."""

    name = CREATE_CONFIG_TOOL
    title = "Create ESPHome configuration"
    annotations = llm.ToolAnnotations(
        read_only=False, destructive=False, idempotent=False, open_world=False
    )
    description = _deprecated(CREATE_CONFIG_TOOL) + (
        "Create a new ESPHome YAML config in /config/esphome; fails if it already "
        f"exists (use {WRITE_YAML_TOOL} to modify). With extra file access "
        "enabled, also creates non-YAML files and subdirectory paths (e.g. C++ in "
        "components/my_component/); missing parent dirs are created."
    )
    parameters = vol.Schema(
        {
            vol.Required("filename"): str,
            vol.Required("content"): str,
        }
    )

    async def _async_run(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: llm.LLMContext
    ) -> dict[str, Any]:
        try:
            filename = _guard(
                args["filename"],
                require_yaml=True,
                allow_extra=_allow_extra_files(hass),
            )
        except ValueError as err:
            return {"error": str(err)}
        path = os.path.join(ESPHOME_CONFIG_DIR, filename)
        if await hass.async_add_executor_job(os.path.exists, path):
            return {"error": f"'{filename}' already exists; use {WRITE_YAML_TOOL}."}
        try:
            await hass.async_add_executor_job(
                _write_file, path, args["content"]
            )
        except OSError as err:
            return {"error": str(err)}
        return {"success": True, "filename": filename, "created": True}


class WriteYamlTool(_Tool):
    """Write (overwrite) an ESPHome YAML configuration file."""

    name = WRITE_YAML_TOOL
    title = "Write ESPHome file"
    annotations = llm.ToolAnnotations(
        read_only=False, destructive=True, idempotent=True, open_world=False
    )
    description = _deprecated(WRITE_YAML_TOOL) + (
        "Write or overwrite an ESPHome YAML config in /config/esphome; validate "
        "or compile afterward to confirm. With extra file access enabled, also "
        "writes non-YAML files and subdirectory paths (e.g. C++ in "
        "components/my_component/); missing parent dirs are created."
    )
    parameters = vol.Schema(
        {
            vol.Required("filename"): str,
            vol.Required("content"): str,
        }
    )

    async def _async_run(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: llm.LLMContext
    ) -> dict[str, Any]:
        try:
            filename = _guard(
                args["filename"],
                require_yaml=True,
                allow_extra=_allow_extra_files(hass),
            )
        except ValueError as err:
            return {"error": str(err)}
        path = os.path.join(ESPHOME_CONFIG_DIR, filename)
        try:
            await hass.async_add_executor_job(
                _write_file, path, args["content"]
            )
        except OSError as err:
            return {"error": str(err)}
        return {"success": True, "filename": filename}


class PatchYamlTool(_Tool):
    """Edit an existing ESPHome YAML configuration file via exact-match
    string replacements, without resending the whole file."""

    name = PATCH_YAML_TOOL
    title = "Patch ESPHome file"
    annotations = llm.ToolAnnotations(
        read_only=False, destructive=True, idempotent=False, open_world=False
    )
    description = _deprecated(PATCH_YAML_TOOL) + (
        "Edit an existing file in /config/esphome by replacing one or more "
        "exact text snippets, instead of resending the whole file's content "
        f"like {WRITE_YAML_TOOL} requires. Each patch's 'old_string' must "
        "match exactly once in the file (after any earlier patches in this "
        "same call have been applied) - zero matches or more than one is an "
        "error, so there's never ambiguity about what changed. Patches apply "
        "in the order given, and nothing is written to disk unless every "
        "patch succeeds (all-or-nothing). The file must already exist; use "
        f"{CREATE_CONFIG_TOOL} for a new file. With extra file access "
        "enabled, also works on non-YAML files and subdirectory paths."
    )
    parameters = vol.Schema(
        {
            vol.Required("filename"): str,
            vol.Required("patches"): vol.All(
                [
                    vol.Schema(
                        {
                            vol.Required("old_string"): str,
                            vol.Required("new_string"): str,
                        }
                    )
                ],
                vol.Length(min=1),
            ),
        }
    )

    async def _async_run(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: llm.LLMContext
    ) -> dict[str, Any]:
        try:
            filename = _guard(
                args["filename"],
                require_yaml=True,
                allow_extra=_allow_extra_files(hass),
            )
        except ValueError as err:
            return {"error": str(err)}
        path = os.path.join(ESPHOME_CONFIG_DIR, filename)
        try:
            content = await hass.async_add_executor_job(_read_file, path)
        except FileNotFoundError:
            return {
                "error": (
                    f"File '{filename}' not found in {ESPHOME_CONFIG_DIR}; "
                    f"use {CREATE_CONFIG_TOOL} to create it."
                )
            }
        except OSError as err:
            return {"error": str(err)}

        patches = args["patches"]
        try:
            patched = await hass.async_add_executor_job(
                _apply_patches, content, patches
            )
        except _PatchNotFound as err:
            return {
                "error": (
                    f"Patch {err.index}: old_string not found "
                    f"({err.old_string[:80]!r}). No changes were written."
                )
            }
        except _PatchAmbiguous as err:
            return {
                "error": (
                    f"Patch {err.index}: old_string matched {err.count} times "
                    f"({err.old_string[:80]!r}); it must match exactly once. "
                    "No changes were written."
                )
            }
        except ValueError as err:
            return {"error": f"{err}. No changes were written."}

        try:
            await hass.async_add_executor_job(_write_file, path, patched)
        except OSError as err:
            return {"error": str(err)}
        return {
            "success": True,
            "filename": filename,
            "patches_applied": len(patches),
        }


class AddSecretTool(_Tool):
    """Insert a key into secrets.yaml (insert-only, write-only)."""

    name = ADD_SECRET_TOOL
    title = "Add ESPHome secret"
    annotations = llm.ToolAnnotations(
        read_only=False, destructive=False, idempotent=False, open_world=False
    )
    description = _deprecated(ADD_SECRET_TOOL) + (
        "Add a secret to /config/esphome/secrets.yaml so a configuration's "
        "!secret references resolve. INSERT-ONLY and WRITE-ONLY: it never reads "
        "or returns existing secret values, and it returns an error if the key "
        "already exists rather than overwriting it. Use this when scaffolding a "
        "new device configuration to ensure every referenced secret exists "
        "(e.g. wifi_password, api_encryption_key, ota_password)."
    )
    parameters = vol.Schema(
        {
            vol.Required("key"): str,
            vol.Required("value"): str,
        }
    )

    async def _async_run(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: llm.LLMContext
    ) -> dict[str, Any]:
        key = args["key"]
        value = args["value"]
        if not re.match(SECRET_KEY_PATTERN, key):
            return {
                "error": (
                    f"Invalid secret key {key!r}; use a snake_case identifier "
                    "(letters, digits, underscore, hyphen)."
                )
            }
        path = os.path.join(ESPHOME_CONFIG_DIR, SECRETS_FILE)
        try:
            await hass.async_add_executor_job(_insert_secret, path, key, value)
        except _SecretKeyExists:
            return {
                "error": (
                    f"Secret {key!r} already exists; refusing to overwrite "
                    "(insert-only). Choose a different key or update it manually."
                )
            }
        except (OSError, ValueError) as err:
            return {"error": str(err)}
        # Deliberately never echo the value back.
        _LOGGER.info("%s: inserted secret key '%s'", ADD_SECRET_TOOL, key)
        return {"success": True, "key": key, "created": True}


# --------------------------------------------------------------------------- #
# Build-cycle tools (dashboard WebSocket spawn protocol)
# --------------------------------------------------------------------------- #
class _BuildTool(_Tool):
    """Base for tools that run a spawn command against one configuration."""

    # Subclasses set: name, description, _method (DashboardClient coroutine name).
    _method: str = ""
    _supports_background: bool = False
    parameters = vol.Schema(
        {
            vol.Required("configuration"): str,
            _VERBOSE: bool,
            _ADDON_SLUG: str,
        }
    )

    async def _async_run(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: llm.LLMContext
    ) -> dict[str, Any]:
        try:
            configuration = _guard(args["configuration"], require_yaml=True)
        except ValueError as err:
            return {"error": str(err)}
        user_id = _user_id(llm_context)
        if self._supports_background and args.get("background"):
            return _start_background_job(
                hass, self._method, self._method, configuration,
                args.get("addon_slug"), user_id, {},
            )
        try:
            client, slug = await _async_build_client(hass, args.get("addon_slug"), user_id)
            result = await getattr(client, self._method)(configuration)
        except ESPHomeMCPError as err:
            return {"error": str(err)}
        return _result_to_dict(
            slug, configuration, result,
            kind=self._method, verbose=bool(args.get("verbose")),
        )


class ValidateTool(_BuildTool):
    """Validate an ESPHome configuration without building it."""

    name = VALIDATE_TOOL
    title = "Validate ESPHome configuration"
    annotations = llm.ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    description = _deprecated(VALIDATE_TOOL) + (
        "Validate an ESPHome configuration file without building it. Returns the "
        "validator's warnings and errors and the exit code (0 = valid); the "
        "resolved-config dump is left out unless verbose=true. Run this after "
        "editing, before compiling — it's much faster than a full compile."
    )
    _method = "validate"


class CompileTool(_BuildTool):
    """Compile an ESPHome configuration into firmware."""

    name = COMPILE_TOOL
    title = "Compile ESPHome firmware"
    annotations = llm.ToolAnnotations(
        read_only=False, destructive=False, idempotent=True, open_world=False
    )
    description = _deprecated(COMPILE_TOOL) + (
        "Compile an ESPHome configuration into firmware. Returns the build log "
        "and exit code (0 = success). Compilation runs to completion before the "
        "result is returned. For a slow first build (which downloads a toolchain "
        "and can exceed the client timeout), pass background=true to get a job_id "
        f"immediately, then poll {JOB_STATUS_TOOL}. Build progress noise is left "
        "out of the log (warnings, errors and results are kept); verbose=true "
        "returns everything."
    )
    _method = "compile"
    _supports_background = True
    parameters = vol.Schema(
        {
            vol.Required("configuration"): str,
            vol.Optional("background", default=False): bool,
            _VERBOSE: bool,
            _ADDON_SLUG: str,
        }
    )


class CleanTool(_BuildTool):
    """Clean cached build files for a configuration."""

    name = CLEAN_TOOL
    title = "Clean ESPHome build files"
    annotations = llm.ToolAnnotations(
        read_only=False, destructive=True, idempotent=True, open_world=False
    )
    description = (
        "Delete cached build artifacts for an ESPHome configuration. Use this "
        "when a build behaves unexpectedly and you want a clean rebuild."
    )
    _method = "clean"


class _FlashTool(_Tool):
    """Base for tools that take an optional target port (upload/run/logs)."""

    _method: str = ""
    parameters = vol.Schema(
        {
            vol.Required("configuration"): str,
            vol.Optional("port", default="OTA"): str,
            vol.Optional("background", default=False): bool,
            _VERBOSE: bool,
            _ADDON_SLUG: str,
        }
    )

    async def _async_run(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: llm.LLMContext
    ) -> dict[str, Any]:
        try:
            configuration = _guard(args["configuration"], require_yaml=True)
        except ValueError as err:
            return {"error": str(err)}
        port = args.get("port", "OTA")
        user_id = _user_id(llm_context)
        if args.get("background"):
            return _start_background_job(
                hass, self._method, self._method, configuration,
                args.get("addon_slug"), user_id, {"port": port},
            )
        try:
            client, slug = await _async_build_client(hass, args.get("addon_slug"), user_id)
            result = await getattr(client, self._method)(configuration, port)
        except ESPHomeMCPError as err:
            return {"error": str(err)}
        response = _result_to_dict(
            slug, configuration, result,
            kind=self._method, verbose=bool(args.get("verbose")),
        )
        response["port"] = port
        return response


class UploadTool(_FlashTool):
    """Flash already-built (or freshly built) firmware to a device."""

    name = UPLOAD_TOOL
    title = "Upload ESPHome firmware"
    annotations = llm.ToolAnnotations(
        read_only=False, destructive=True, idempotent=False, open_world=True
    )
    description = (
        "Upload (flash) firmware for an ESPHome configuration to a device. "
        "'port' defaults to 'OTA' (over-the-air); pass a device IP/hostname or "
        "serial port to target it explicitly. Returns the upload log and exit "
        f"code. Pass background=true to run as a job and poll {JOB_STATUS_TOOL}."
    )
    _method = "upload"


class RunTool(_FlashTool):
    """Compile and upload in a single step."""

    name = RUN_TOOL
    title = "Compile and upload ESPHome firmware"
    annotations = llm.ToolAnnotations(
        read_only=False, destructive=True, idempotent=False, open_world=True
    )
    description = _deprecated(RUN_TOOL) + (
        "Compile an ESPHome configuration AND upload it to the device in one "
        "step (the equivalent of the dashboard 'Install' action). 'port' "
        "defaults to 'OTA'. Returns the combined build + upload log. Pass "
        f"background=true to run as a job and poll {JOB_STATUS_TOOL}."
    )
    _method = "run"


def _make_log_filter(args: dict[str, Any]) -> LogFilter:
    """Build a fresh LogFilter from validated logs-tool arguments.

    Raises ``re.error`` for an invalid ``/regex/`` search.
    """
    return LogFilter(
        min_level=LOG_LEVELS[args.get("level") or "very_verbose"],
        tags=list(args.get("tags") or []),
        exclude_tags=list(args.get("exclude_tags") or []),
        search=args.get("search") or None,
        context=int(args.get("context") or 0),
        include_config_dump=bool(args.get("include_config_dump", False)),
    )


def _log_response(
    slug: str,
    configuration: str,
    result: Any,
    flt: LogFilter,
    max_seconds: float,
    mode: str,
) -> dict[str, Any]:
    """Tool response for a finished capture, with filter stats and a hint when
    nothing came back."""
    # A log stream never exits on its own: a capture that ran out its window
    # or line budget is a success, not a missing exit code.
    if result.exit_code is None and result.truncated:
        result.exit_code = 0
    response = _result_to_dict(slug, configuration, result)
    response["mode"] = mode
    response["ended_by"] = result.end_reason
    response.update(_log_stats(flt))
    if not result.lines:
        if flt.lines_received:
            response["note"] = (
                f"Received {flt.lines_received} log lines but none matched the "
                "filters; loosen level/tags/search or set include_config_dump."
            )
        elif mode == "device" and flt.min_level < LOG_LEVELS["very_verbose"]:
            level = flt.describe()["level"]
            response["note"] = (
                f"The device sent no log lines at level '{level}' or more severe in "
                f"{max_seconds:g}s (the level is applied on the device). Lower or "
                "drop 'level' to see more."
            )
        elif mode == "device":
            response["note"] = (
                f"The device sent no log lines in {max_seconds:g}s. It may be idle "
                "(try a longer or background capture and trigger the behaviour), "
                "or its logger: level may be set too low."
            )
        else:
            response["note"] = f"No log lines were received in {max_seconds:g}s."
    return response


def _log_stats(flt: LogFilter) -> dict[str, Any]:
    return {
        "lines_received": flt.lines_received,
        "lines_returned": flt.lines_returned,
        "filters": flt.describe(),
    }


async def _capture_logs(
    hass: HomeAssistant,
    *,
    configuration: str,
    address: str | None,
    addon_slug: str | None,
    user_id: str | None,
    max_seconds: float,
    max_lines: int,
    filter_args: dict[str, Any],
    no_states: bool,
    on_line: Callable[[str], None] | None = None,
    stop_event: asyncio.Event | None = None,
) -> dict[str, Any]:
    """Capture a bounded, filtered window of device logs.

    Prefers streaming directly from the device's native API (works on both the
    classic dashboard and the new Device Builder); falls back to the dashboard
    log stream. Returns the tool response (or ``{"error": ...}``).
    """
    # Identify the device (name + address) from dashboard inventory.
    name: str | None = None
    dash_client: DashboardClient | None = None
    slug: str | None = None
    try:
        dash_client, slug = await _async_dashboard(hass, addon_slug, user_id)
        for dev in await dash_client.inventory():
            if dev.get("configuration") == configuration:
                name = dev.get("name")
                address = address or dev.get("address")
                break
    except ESPHomeMCPError:
        pass  # dashboard may be unreachable; device-direct can still work

    # 1. Direct from the device (backend-independent) if it's adopted in HA.
    device_error: str | None = None
    creds = _match_device(_esphome_credentials(hass), name=name, address=address)
    if creds:
        host = address or creds["host"]
        flt = _make_log_filter(filter_args)
        try:
            # HA's shared zeroconf: without it aioesphomeapi makes its own for
            # .local names and closes HA's shared one on disconnect.
            aiozc = await zeroconf.async_get_async_instance(hass)
            result = await async_stream_device_logs(
                host,
                port=creds["port"],
                password=creds["password"],
                noise_psk=creds["noise_psk"],
                max_seconds=max_seconds,
                max_lines=max_lines,
                line_filter=flt,
                on_line=on_line,
                stop_event=stop_event,
                zeroconf_instance=aiozc,
            )
        except DeviceLogError as err:
            device_error = str(err)
        else:
            response = _log_response(slug or "", configuration, result, flt, max_seconds, "device")
            response["address"] = host
            return response

    # 2. Dashboard fallback: /ws devices/logs on the Device Builder, or the
    #    legacy /logs spawn on a classic dashboard (handled by _BuildClient).
    if dash_client is None:
        return {
            "error": device_error
            or "No reachable ESPHome dashboard, and the device is not adopted "
            "in Home Assistant for direct log streaming."
        }
    flt = _make_log_filter(filter_args)
    try:
        build_client, _ = await _async_build_client(hass, addon_slug, user_id)
        result = await build_client.logs(
            configuration,
            "OTA",
            max_seconds=max_seconds,
            max_lines=max_lines,
            line_filter=flt,
            on_line=on_line,
            stop_event=stop_event,
            no_states=no_states,
        )
    except ESPHomeMCPError as err:
        msg = str(err)
        if device_error:
            msg += f" | device-direct also failed: {device_error}"
        elif not creds:
            msg += (
                " | tip: adopt this device in Home Assistant's ESPHome "
                "integration to enable direct log streaming."
            )
        return {"error": msg}
    return _log_response(slug or "", configuration, result, flt, max_seconds, "dashboard")


async def _run_logs_job(hass: HomeAssistant, job: Job, capture_args: dict[str, Any]) -> None:
    """Background driver for the logs tool with background=true."""
    try:
        response = await _capture_logs(
            hass, **capture_args, on_line=job.lines.append, stop_event=job.stop_event
        )
        if "error" in response:
            job.status = "error"
            job.error = response["error"]
        else:
            job.exit_code = response["exit_code"]
            job.status = "done"
            job.details = {
                key: response[key]
                for key in (
                    "mode", "address", "ended_by", "lines_received",
                    "lines_returned", "filters", "note",
                )
                if key in response
            }
    except Exception as err:  # noqa: BLE001 - a job must always finish
        job.status = "error"
        job.error = str(err)
    finally:
        job.finished_at = time.time()


class LogsTool(_Tool):
    """Capture a bounded, filterable window of live device logs."""

    name = LOGS_TOOL
    title = "Capture ESPHome device logs"
    annotations = llm.ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=True
    )
    description = (
        "Capture live logs from a running ESPHome device. Streams directly from "
        "the device when it is adopted in Home Assistant, otherwise via the "
        "dashboard. Filter with 'level' (minimum severity), 'tags' / "
        "'exclude_tags' (component tags, '*' globs, e.g. ['race', "
        "'esp32_ble*']), and 'search' (case-insensitive text, or /regex/), with "
        "'context' lines around matches. The startup config dump is skipped "
        "unless include_config_dump=true. A direct capture lasts at most "
        f"{SYNC_LOG_MAX_SECONDS}s; for longer captures, or to capture while "
        "something is triggered on the device, pass background=true, then poll "
        f"{JOB_STATUS_TOOL} (stop=true ends it early). 'max_lines' counts lines "
        "kept after filtering."
    )
    parameters = vol.Schema(
        {
            vol.Required("configuration"): str,
            vol.Optional("address"): str,
            vol.Optional("max_seconds", default=SYNC_LOG_MAX_SECONDS): vol.All(
                vol.Coerce(float), vol.Range(min=1, max=BACKGROUND_LOG_MAX_SECONDS)
            ),
            vol.Optional("max_lines", default=DEFAULT_LOG_LINES): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=MAX_LOG_LINES)
            ),
            vol.Optional("level"): vol.In(list(LOG_LEVELS)),
            vol.Optional("tags"): [str],
            vol.Optional("exclude_tags"): [str],
            vol.Optional("search"): str,
            vol.Optional("context", default=0): vol.All(
                vol.Coerce(int), vol.Range(min=0, max=MAX_LOG_CONTEXT)
            ),
            vol.Optional("include_config_dump", default=False): bool,
            vol.Optional("no_states", default=False): bool,
            vol.Optional("background", default=False): bool,
            _ADDON_SLUG: str,
        }
    )

    async def _async_run(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: llm.LLMContext
    ) -> dict[str, Any]:
        try:
            configuration = _guard(args["configuration"], require_yaml=True)
        except ValueError as err:
            return {"error": str(err)}
        try:
            _make_log_filter(args)
        except re.error as err:
            return {"error": f"Invalid search regex {args.get('search')!r}: {err}"}

        background = bool(args.get("background"))
        max_seconds = float(args.get("max_seconds", SYNC_LOG_MAX_SECONDS))
        clamped_note: str | None = None
        if not background and max_seconds > SYNC_LOG_MAX_SECONDS:
            clamped_note = (
                f"max_seconds was reduced from {max_seconds:g} to "
                f"{SYNC_LOG_MAX_SECONDS}: longer calls can be cut off by a proxy "
                "(HTTP 502). Use background=true for longer captures."
            )
            max_seconds = SYNC_LOG_MAX_SECONDS

        capture_args = {
            "configuration": configuration,
            "address": args.get("address"),
            "addon_slug": args.get("addon_slug"),
            "user_id": _user_id(llm_context),
            "max_seconds": max_seconds,
            "max_lines": int(args.get("max_lines", DEFAULT_LOG_LINES)),
            "filter_args": {
                key: args[key]
                for key in ("level", "tags", "exclude_tags", "search", "context", "include_config_dump")
                if key in args
            },
            "no_states": bool(args.get("no_states", False)),
        }

        if background:
            job = _job_registry(hass).create(
                "logs", configuration, args.get("addon_slug"), stoppable=True
            )
            hass.async_create_background_task(
                _run_logs_job(hass, job, capture_args),
                name=f"esphome_mcp_bridge_logs_{job.id}",
            )
            response = job.to_dict()
            response["max_seconds"] = max_seconds
            response["note"] = (
                "Log capture started in the background. Trigger whatever you want "
                f"to observe, then poll {JOB_STATUS_TOOL} with this job_id "
                "(wait_seconds to block briefly); pass stop=true to end the "
                f"capture early. It ends on its own after {max_seconds:g}s or "
                f"{capture_args['max_lines']} kept lines."
            )
            return response

        response = await _capture_logs(hass, **capture_args)
        if clamped_note:
            response["note"] = (
                f"{clamped_note} {response['note']}" if "note" in response else clamped_note
            )
        return response


class JobStatusTool(_Tool):
    """Poll (or stop) a background job."""

    name = JOB_STATUS_TOOL
    title = "Check ESPHome job"
    annotations = llm.ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    description = (
        "Check a background ESPHome job (compile/upload/run, or a log capture, "
        "started with background=true). Returns status ('running'/'done'/"
        "'error'), exit code, and the output captured so far. 'wait_seconds' "
        f"blocks until the job finishes, up to {JOB_STATUS_MAX_WAIT}s per call. "
        "stop=true ends a running log capture early and returns what it "
        "collected. Build output is trimmed to warnings, errors and results "
        "unless verbose=true."
    )
    parameters = vol.Schema(
        {
            vol.Required("job_id"): str,
            vol.Optional("wait_seconds", default=0): vol.All(
                vol.Coerce(float), vol.Clamp(min=0, max=JOB_STATUS_MAX_WAIT)
            ),
            vol.Optional("stop", default=False): bool,
            _VERBOSE: bool,
        }
    )

    async def _async_run(
        self, hass: HomeAssistant, args: dict[str, Any], llm_context: llm.LLMContext
    ) -> dict[str, Any] | llm.ToolResult:
        job_id = args["job_id"]
        job = _job_registry(hass).get(job_id)
        if job is None:
            return {"error": f"No job with id {job_id!r} (it may have expired)."}
        wait = float(args["wait_seconds"])
        if args["stop"]:
            if not job.stoppable:
                return {
                    "error": f"Job {job_id} is a {job.kind} job; only log captures "
                    "can be stopped early."
                }
            if job.stop_event is not None:
                job.stop_event.set()
            # Give the capture a moment to wind down and report its result.
            wait = max(wait, JOB_STOP_GRACE_SECONDS)
        deadline = time.monotonic() + wait
        while not job.is_finished and time.monotonic() < deadline:
            await asyncio.sleep(min(0.5, max(0.05, deadline - time.monotonic())))
        response = job.to_dict()
        if job.kind in _VALIDATE_KINDS | _BUILD_KINDS:
            output, omitted = _trimmed_output(
                job.kind, list(job.lines), job.exit_code, bool(args["verbose"])
            )
            response["output"] = "\n".join(output.splitlines()[-MAX_JOB_OUTPUT_LINES:])
            response["omitted_lines"] = omitted
            if omitted:
                response["note"] = _omitted_note(omitted)
        # A job that failed is reported in the data; the poll itself succeeded.
        return llm.ToolResult(data=response)


# --------------------------------------------------------------------------- #
# The LLM tools platform
# --------------------------------------------------------------------------- #
_API_PROMPT = (
    "You can manage ESPHome devices running inside Home Assistant across a full "
    "development cycle: discover the installed ESPHome add-on channels, take "
    "inventory of devices, read/create/write YAML configurations in "
    "/config/esphome, then validate, compile, upload (flash), run, and stream "
    "logs via the ESPHome dashboard. A typical flow is: list devices -> read or "
    "create a config -> write changes -> validate -> compile -> run (flash) -> "
    f"check logs. When scaffolding a new config, use {ADD_SECRET_TOOL} to insert "
    "any referenced secrets (it never overwrites existing ones). Never read, "
    "write, or build secrets.yaml directly. Calls that wait are cut off by "
    "proxies after about 45 seconds: run slow compiles/uploads with "
    f"background=true and poll {JOB_STATUS_TOOL}. {LOGS_TOOL} captures at "
    "most 30 seconds directly; use background=true to capture longer or while "
    "the user triggers something, and narrow captures with level, tags and "
    "search. Prefer validating before compiling, and report exit codes and "
    f"relevant log lines back to the user. Prefer {PATCH_YAML_TOOL} over "
    f"{WRITE_YAML_TOOL} when making small, targeted edits to a file that "
    "already exists - it avoids resending the entire file's contents. Use "
    f"{WRITE_YAML_TOOL} only for a full rewrite, and {CREATE_CONFIG_TOOL} "
    "for a brand-new file."
)

# Appended to the prompt while ESPHome Device Builder's MCP server is connected.
_DEVICE_BUILDER_PROMPT = (
    " ESPHome Device Builder's own MCP tools are also set up in Home Assistant. "
    "Where a tool here is marked DEPRECATED, use the Device Builder tool it "
    "names instead if you have it; keep using these tools for non-YAML "
    f"files, {LOGS_TOOL} (background capture, text search), {UPLOAD_TOOL} "
    f"(flash without recompiling) and {CLEAN_TOOL}."
)

# Appended to the prompt only when the 'extra file access' option is enabled.
_EXTRA_FILES_PROMPT = (
    " Extra file access is enabled: the read/create/write tools may also operate "
    "on non-YAML files (e.g. C++ in a custom components/ directory) and accept "
    "relative subdirectory paths such as components/my_component/sensor.h. "
    "secrets.yaml remains off-limits, and paths can never escape /config/esphome."
)


@callback
def async_get_tools(
    hass: HomeAssistant, llm_context: llm.LLMContext, api_id: str
) -> LLMTools | None:
    """Add the ESPHome tools to the built-in "Home Assistant" LLM API.

    That API is admin-only, which matches the ESPHome add-on (``panel_admin``):
    the Supervisor rejects ingress sessions for non-admin users anyway. Nothing
    is offered to other APIs (such as Assist) or while the integration has no
    loaded config entry.
    """
    if api_id != llm.LLM_API_HOME_ASSISTANT:
        return None
    if not hass.config_entries.async_loaded_entries(DOMAIN):
        return None
    prompt = _API_PROMPT
    if _allow_extra_files(hass):
        prompt += _EXTRA_FILES_PROMPT
    if any(
        entry.state is ConfigEntryState.LOADED
        for entry in device_builder_mcp_entries(hass)
    ):
        prompt += _DEVICE_BUILDER_PROMPT
    return LLMTools(
        tools=[
            ListAddonsTool(),
            ListDevicesTool(),
            ReadYamlTool(),
            CreateConfigTool(),
            WriteYamlTool(),
            PatchYamlTool(),
            AddSecretTool(),
            ValidateTool(),
            CompileTool(),
            CleanTool(),
            UploadTool(),
            RunTool(),
            LogsTool(),
            JobStatusTool(),
        ],
        prompt=prompt,
    )
