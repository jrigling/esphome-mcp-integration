# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Is

Two deliverables from one repo, mirroring the `python-jebao` / `homeassistant-jebao` split:

1. **`esphome_mcp_client/`** — a pure-Python async transport library (no Home Assistant imports), published to PyPI as **`esphome-mcp-client`**.
2. **`custom_components/esphome_mcp_bridge/`** — a Home Assistant custom integration (domain `esphome_mcp_bridge`) that registers a custom LLM API. It depends on the client via `manifest.json` `requirements` (exact `==` pin).

The integration exposes a full ESPHome dev cycle to AI agents via HA's MCP server: discover add-ons → inventory devices → read/create/write YAML → validate → compile → upload/run → logs → clean.

## Commands

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"              # install client lib + dev tooling
ruff check esphome_mcp_client tests  # lint
pytest                               # run all tests
pytest tests/test_dashboard.py -k inventory   # single test
python -m build && twine check dist/*         # verify packaging
```

Tests use `aioresponses` to mock HTTP; they cover the client library only (no HA test harness here).

## Architecture

`esphome_mcp_client` is transport-only and HA-agnostic so it can be unit-tested and reused:

- `supervisor.py` — `SupervisorClient`: discovers ESPHome add-ons via `GET /addons` (matches any slug/name containing `esphome`), ranks them stable > beta > dev (running preferred), and resolves how to reach each add-on's dashboard via `async_dashboard_target` (from `GET /addons/{slug}/info`). Preferred path is the **Supervisor ingress proxy** (`http://supervisor/ingress/<token>/…`, token = last segment of `ingress_entry`), because the new Device Builder peer-guards its ingress port to loopback + Supervisor only — direct `hostname:ingress_port` access 403s. `open_dashboard_connection(target, user_id)` mints a per-call `ingress_session` cookie via `POST /ingress/session` with body `{"user_id": ...}`. Falls back to direct `hostname:ingress_port` (port 6052 default) for add-ons without ingress. The transport is the caller's: `SupervisorClient(session, token)` sends a bearer token over TCP, and `SupervisorClient(session, base_url=..., auth_headers=...)` takes headers as-is (empty on the Supervisor's Unix socket). Proxied targets are built on that `base_url`, so their traffic must use the same session.
- `dashboard.py` — `DashboardClient`: talks the **legacy** ESPHome dashboard protocol. REST for `/devices`, `/ping`, `/edit`, `/json-config` (still used for inventory + config read/write); WebSocket "spawn" protocol for `/compile|/upload` (and `/validate|/clean|/run|/logs`, which exist only on a classic dashboard).
- `logtext.py` — pure text helpers: `strip_ansi` (real escapes and the literal `\033` form `esphome` prints in dashboard mode), `parse_log_line` (`[L][tag:line][thread]: msg`, optional `[HH:MM:SS.mmm]` prefix), and the streaming `LogFilter` (level, tag globs, search with `grep -C` style context, config-dump skip). Reused by `output.py`.
- `output.py` — `trim_validate_output` (keeps `esphome` log lines, details after an `ERROR`, and everything from `Failed config` on; drops the success config dump), `trim_build_output` (drops known progress noise only, keeps compiler diagnostics + excerpts, keeps the last 40 lines unfiltered on failure), and `clean_output` (verbose: strip ANSI only). The integration applies them to build tools and build-job status unless `verbose=true`.
- `log_capture.py` — `async_capture`: runs any line stream until its own window ends, `max_lines` **kept** lines, or a `stop_event`; reports `end_reason`. Used by all three log paths.
- `device_logs.py` — native-API logs. `subscribe_logs` **must** get an explicit `log_level`: unset, the protobuf default `0` is `LOG_LEVEL_NONE` and the device sends nothing (#10). `dump_config` follows the filter's `include_config_dump`.
- `ws_client.py` — `WsClient`: the new Device Builder **multiplexed `/ws`** command API that replaced the per-operation spawn endpoints. Sends `CommandMessage {command, message_id, args}`, demuxes `Event`/`Result`/`Error` frames by `message_id`. Build ops (`firmware/compile|upload|clean`) submit a job then `firmware/follow_job` to stream output; stream ops (`devices/validate|logs`) stream directly. Pre-authenticated on the trusted ingress site. The integration's `_BuildClient` (in `llm.py`) runs build/stream tools on `WsClient`, falling back to `DashboardClient`'s legacy spawn only when `/ws` is absent (`WsUnavailableError` = classic dashboard). Inventory (`/devices`) and config (`/edit`) still ride the legacy REST for now (migration to `devices/list`/`get_config`/`update_config` tracked in issue #4).

The integration's `llm.py` is an **LLM tools platform** (HA 2026.11+, `homeassistant.components.llm`): HA loads it on its own and calls `async_get_tools(hass, llm_context, api_id)`, which returns `LLMTools(tools, prompt)` only for `llm.LLM_API_HOME_ASSISTANT` (the built-in, admin-only "Home Assistant" API) and only while a config entry is loaded; every other API gets `None`. There is no custom `llm.API` any more, and `async_setup_entry` only caches options. Tools subclass `_Tool`, which sets `integration = DOMAIN`, validates `tool_args` against `parameters`, and wraps the dict that `_async_run` returns in `llm.ToolResult` (`error=True` when it has a non-None `error`; `job_status` returns its own `ToolResult` so polling a failed job isn't a failed call). Each tool also sets `title` and `annotations`. Installation is UI-only: a confirm-only, single-instance config flow (`config_flow.py`) — there is no YAML setup and no `async_setup`.

## Critical protocol facts (verified against ESPHome + Device Builder source)

- There is **no `/api/v1/jobs` REST endpoint** (an early spec assumed one). Compile/logs/etc. are **WebSocket**, spawn protocol:
  - client → `{"type": "spawn", "configuration": "x.yaml", "port": "OTA"}`
  - server → `{"event": "line", "data": "<chunk>"}` repeated, then `{"event": "exit", "code": <int>}`
- `/logs` never sends an `exit` frame for a healthy device, so `DashboardClient.logs()` is bounded by `max_seconds` / `max_lines` and sets `truncated`.
- ESPHome add-on slugs: `5c53de3b_esphome` (stable), `5c53de3b_esphome-beta`, `5c53de3b_esphome-dev`. Discovery matches the `esphome` substring rather than hard-coding the repo hash.

## HA LLM contract (verified against HA 2026.11.0 `helpers/llm.py` + `components/llm`)

- `llm.Tool` is a **plain class** — set `name` / `title` / `description` / `parameters` (a `vol.Schema`) / `annotations` (`llm.ToolAnnotations`, kw-only; defaults are the least safe case) / `integration` as **class attributes**; do NOT call `super().__init__`. `async_call(self, hass, tool_input, llm_context)` returns `llm.ToolResult(data, error=False)`. Returning a dict is deprecated (breaks 2027.11), and so is a tool without `integration` (breaks 2027.10).
- Platform tool names **must** be prefixed `esphome_mcp_bridge__` (enforced from 2027.3). They're built with `_tool_name()`, and the `*_TOOL` constants are what descriptions and prompts use to name other tools; never hard-code a tool name in text.
- **HA does not validate tool arguments against `parameters`** (neither `APIInstance.async_call_tool` nor `mcp_server` calls it). `_Tool.async_call` does it for every tool.
- MCP Server maps `annotations` to MCP hints, `ToolResult.error` to `isError`, and in read-only mode serves only `read_only` tools.
- HA 2026.11 requires **Python 3.14**. Run the HA tests in a 3.14 venv with `homeassistant==2026.11.0` (the minimum) and the current release, plus `hassil`, `home-assistant-intents` and the `aiohasupervisor` version from that release's `hassio/manifest.json` (`pytest tests/ha`). Without `aiohasupervisor` the hassio handler can't be imported and the bridge silently takes the 2026.11 TCP path.

## Device Builder MCP overlap (issue #14)

Device Builder's built-in MCP server (`/api/mcp`, reached from HA through the `mcp` integration, API id `mcp-<addon slug>`) replaces part of the bridge. Overlapping tools are listed in `DEVICE_BUILDER_REPLACEMENTS` in `llm.py`; their descriptions start with `_deprecated()`. `device_builder_mcp_entries()` finds that integration's entries by the `slug` that Supervisor discovery stores. While one is loaded, the prompt adds `_DEVICE_BUILDER_PROMPT`, and setup raises the `device_builder_mcp_overlap` Repairs issue. Removal waits on two upstream gaps: HA's `mcp` API has no `requires_admin`, and Device Builder declares no tool annotations.

## Security invariants (do not weaken)

In `llm.py`: `_sanitize_filename()` rejects `..`, absolute paths, `\`, and empty/`.` path segments; `_guard()` blocks `secrets.yaml`/`secrets.yml` **by basename at any depth** and (for writes/builds) enforces `.yaml`/`.yml`. File tools are always joined under `ESPHOME_CONFIG_DIR` (`/config/esphome`). Supervisor access goes through `_supervisor()` in `llm.py`: on HA 2026.12+ it uses Core's own `hassio.handler.get_supervisor_connection(hass)` (Unix socket, no token); on 2026.11 it falls back to `os.environ["SUPERVISOR_TOKEN"]`, read at call time and never stored. `async_get_tools` serves the tools **only** to the admin-only `homeassistant` API; never return them for Assist or any other non-admin API.

**Extra file access option** (`CONF_ALLOW_EXTRA_FILES`, default off): a config/options-flow boolean for ESPHome configs that need local C++ in a `components/` directory. When enabled, the read/create/write/patch tools pass `allow_extra=True` to `_guard()`, which (a) permits relative subdirectory paths and (b) lifts the `.yaml`/`.yml` requirement. It does **not** relax anything else: `..`/absolute/secrets are still blocked, and **build tools never pass it** — a configuration to validate/compile/flash is always a top-level YAML file. The effective value is cached in `hass.data[DOMAIN]["allow_extra_files"]` (options override install-time `data`), refreshed live by an `add_update_listener`, and read per-call by `_allow_extra_files()`; the API prompt gains `_EXTRA_FILES_PROMPT` when on. `_write_file()` `makedirs` parent dirs so writes into a new subdir succeed, and writes atomically (temp file + `os.replace`, keeping the target's mode and writing through symlinks) so a failed write never truncates the original — the `patch_yaml` tool relies on this, since the agent holds no full copy to recover from.

## Releasing

The two deliverables version and ship **independently**, each driven by its own git tag prefix. See [PYPI_SETUP.md](PYPI_SETUP.md) for PyPI specifics.

### Tag scheme

| Tag prefix | Example | Ships | Trigger |
| --- | --- | --- | --- |
| `client-v*` | `client-v0.1.2` | the PyPI client library `esphome-mcp-client` | push of the tag runs `publish.yml` (build → `twine check` → upload, `--skip-existing`) |
| `v*` | `v0.3.5` | the HACS **integration** version | create a **GitHub Release** on the tag; HACS serves it to users |

`client-v*` and `v*` advance on different cadences — a `v*` integration release that doesn't change the transport library needs **no** new `client-v*` tag (it just keeps its existing `manifest.json` pin).

### Cutting a client (PyPI) release

1. Bump `pyproject.toml` `version` **and** `esphome_mcp_client/__init__.py` `__version__` together (they must match — `twine check` and the egg metadata depend on it).
2. Commit, then tag `client-vX.Y.Z` and push the tag. `publish.yml` publishes to PyPI. `--skip-existing` makes a re-run safe.

### Cutting an integration (HACS) release

1. If the integration needs the just-published client, bump the **exact `==` pin** in `custom_components/esphome_mcp_bridge/manifest.json` `requirements` to that client version.
2. Bump the integration `version` in `manifest.json`.
3. Commit, tag `vX.Y.Z`, push, and publish a **GitHub Release** on that tag.

Order matters when both change: release the client (`client-v*`) **first** so the version the integration pins already exists on PyPI before users install the new integration.

## Networking caveat

Dashboard traffic is routed through the Supervisor ingress proxy (see `supervisor.py`), so the add-on sees the Supervisor as the TCP peer and its ingress peer guard is satisfied. Session creation (`POST /ingress/session`) must come from Home Assistant Core itself, which is where this integration runs. Since **HA 2026.12** (core#189360) Core reaches the Supervisor over its Unix socket, and the Supervisor flags Core's token used over TCP with the Repairs issue `issue_core_deprecated_tcp_api_request` (core#189499, breaks 2027.6). So `_supervisor()` uses Core's connection: the Supervisor API calls **and** the ingress proxy traffic go over the socket session, as Core's own ingress view does. (`/ingress/<token>/…` is a passthrough path the Supervisor doesn't token-check, so only `/addons`, `/addons/{slug}/info` and `/ingress/session` raised the issue.) Direct `hostname:port` targets use HA's ordinary session. Since **Supervisor 2026.10** (PR home-assistant/supervisor#7308) the body must also carry a `user_id` of an active HA user (an empty body → 400), and because the ESPHome add-on is `panel_admin`, the proxy 403s unless that user is an admin (owner or `system-admin` group). `llm.py` passes the invoking user from `llm_context.context.user_id` — never substitute the owner or another ambient identity, as that would let a non-admin MCP user reach an admin-only add-on. Background jobs capture the user_id when they start. The `dashboard_target_cache` in `llm.py` caches the stable (base_url, ingress_token) per slug; if an add-on is reinstalled its token changes, so a HA restart (which clears the cache) is the recovery path. The direct `hostname:ingress_port` fallback remains for classic dashboards without a peer guard.
