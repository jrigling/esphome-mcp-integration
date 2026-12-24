# ESPHome MCP Bridge

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=jrigling&repository=esphome-mcp-integration&category=integration)
[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=esphome_mcp_bridge)

Drive a **full ESPHome development cycle from an AI agent** (e.g. Claude Code
via Home Assistant's MCP server). This repo ships a Home Assistant custom
integration that adds ESPHome tools to Home Assistant's built-in, admin-only
**Home Assistant** LLM API, backed by a small reusable PyPI client library.

```
AI agent ── MCP ──► Home Assistant ──► "Home Assistant" LLM API (ESPHome tools)
                                          │
                          ┌───────────────┴───────────────┐
                          ▼                                ▼
                 /config/esphome (files)        ESPHome dashboard add-on
                                                (stable / beta / dev) via
                                                Supervisor internal network
```

## Why this works without sidecars

The integration runs **inside Home Assistant Core**, so it has:

- **Native filesystem access** to `/config/esphome` for reading, creating, and
  writing YAML — reliable and independent of which add-on is installed.
- **Internal network access** to the ESPHome dashboard add-on through the
  Supervisor, reaching the dashboard's container directly (no ingress auth, no
  exposed ports) for validate / compile / upload / run / logs.

No changes to the ESPHome add-on and no external containers required.

## The development-cycle tools

The integration is an LLM tools platform: Home Assistant adds these tools to its
built-in **Home Assistant** LLM API, which only admin users can use. Tool names
carry the integration's domain as a prefix, as Home Assistant requires:

| Tool | Purpose |
|------|---------|
| `esphome_mcp_bridge__list_addons` | Discover installed ESPHome channels (stable/beta/dev), versions, state |
| `esphome_mcp_bridge__list_devices` | Inventory devices: name, version, platform, integrations, **online** status |
| `esphome_mcp_bridge__read_yaml` | Read a config from `/config/esphome` |
| `esphome_mcp_bridge__create_config` | Create a **new** config (fails if it exists) |
| `esphome_mcp_bridge__write_yaml` | Overwrite an existing config |
| `esphome_mcp_bridge__patch_yaml` | Edit an existing config via exact-match `{old_string, new_string}` replacements, without resending the whole file |
| `esphome_mcp_bridge__add_secret` | Insert a key into `secrets.yaml` — **insert-only, write-only** (never reads/returns values; errors if the key exists) |
| `esphome_mcp_bridge__validate` | Validate a config without building (returns warnings/errors; the resolved-config dump is left out unless `verbose=true`) |
| `esphome_mcp_bridge__compile` | Compile firmware (returns the trimmed log + exit code; `background=true` for slow builds) |
| `esphome_mcp_bridge__upload` | Flash firmware to a device (`port` defaults to `OTA`) |
| `esphome_mcp_bridge__run` | Compile **and** flash in one step (dashboard "Install") |
| `esphome_mcp_bridge__logs` | Capture live device logs, filtered by level, tag and text — streams **directly from the device** (works on classic dashboard *and* Device Builder) when it's adopted in HA, else falls back to the dashboard. Up to 30 s directly, or in the background (see below) |
| `esphome_mcp_bridge__clean` | Remove cached build artifacts |
| `esphome_mcp_bridge__job_status` | Poll a background compile/upload/run or log capture; `stop=true` ends a log capture early |

A typical agent flow: **list devices → read/create config → write → validate →
compile → run → check logs**.

### Build output

Validate, compile, upload, run and clean return only the lines that matter:
`esphome`'s own `INFO` / `WARNING` / `ERROR` lines, compiler diagnostics with
their code excerpts, the whole `Failed config` section, and results such as the
RAM/Flash summary. CMake and ninja progress, PlatformIO step lines, the size
table and a successful validation's resolved-config dump are left out, and the
response says how many lines (`omitted_lines`). When a build fails, its last 40
lines are always kept as-is. Pass `verbose=true` (also on `esphome_mcp_bridge__job_status`)
for the full output. ANSI colour codes are always stripped.

### Logs

`esphome_mcp_bridge__logs` options:

| Option | Meaning |
|---|---|
| `level` | Minimum severity: `error`, `warn`, `info`, `config`, `debug`, `verbose`, `very_verbose` (default). In device mode the device itself filters at this level |
| `tags` / `exclude_tags` | Component tags to keep or drop, with `*` globs, e.g. `["race", "esp32_ble*"]` |
| `search` | Case-insensitive text, or `/regex/` (`/regex/i` for case-insensitive) |
| `context` | Lines kept before and after each `search` match (`--` separates groups) |
| `include_config_dump` | Include the device's startup config dump (skipped by default) |
| `no_states` | Dashboard mode: don't print entity state changes |
| `max_lines` | Lines to keep **after** filtering (default 500), so a narrow filter can wait for matches |
| `max_seconds` | Capture window. Capped at 30 s unless `background=true` (up to 600 s) |
| `background` | Return a `job_id` at once and keep capturing; poll `esphome_mcp_bridge__job_status`, and pass `stop=true` once you've seen what you need |

Responses report `lines_received`, `lines_returned`, the filters applied, and
`ended_by` (`window`, `max_lines`, `stopped` or `closed`), plus a `note` when
nothing came back.

**Why 30 seconds:** proxies in front of Home Assistant (Nabu Casa remote access,
reverse proxies) cut off requests at roughly 45 s with HTTP 502. Anything that
would take longer — slow compiles, long log captures — should use
`background=true`.

Each build tool accepts an optional `addon_slug` to target a specific channel;
omit it to use the default (stable preferred over beta over dev).

## Multi-channel discovery

`esphome_mcp_bridge__list_addons` queries the Supervisor for every installed add-on whose
slug or name matches `esphome` (`5c53de3b_esphome`, `…_esphome-beta`,
`…_esphome-dev`). The bridge resolves each add-on's internal hostname and port
from the Supervisor, so it adapts automatically rather than hard-coding a URL.

## Requirements

- Home Assistant with the Supervisor (HA OS or Supervised install)
- An ESPHome dashboard add-on installed (classic dashboard **or** the new
  Device Builder — both speak the protocol this bridge uses)
- Home Assistant 2026.11.0+ (LLM tools platform)

## Installation

### HACS (integration)

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=jrigling&repository=esphome-mcp-integration&category=integration)

1. Click the badge above (or add this repository as a custom HACS repository,
   type *Integration*).
2. Install **ESPHome MCP Bridge** and restart Home Assistant.
3. Add the integration — click the badge below, or go to **Settings → Devices &
   Services → Add Integration**, search **ESPHome MCP Bridge**, and select
   **Submit**. There's nothing to configure — it's a single-instance,
   confirm-only setup.

   [![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=esphome_mcp_bridge)
4. The ESPHome tools are now part of Home Assistant's built-in **Home
   Assistant** LLM API. To expose them to an AI agent, point Home Assistant's
   MCP Server at that API — see
   [Connecting an AI agent](#connecting-an-ai-agent-mcp) below.

### Manual

Copy `custom_components/esphome_mcp_bridge/` into your HA
`config/custom_components/`, restart, then add it from **Settings → Devices &
Services → Add Integration** as above.

> Home Assistant installs the `esphome-mcp-client` PyPI dependency
> automatically (declared in the integration manifest).

## Connecting an AI agent (MCP)

Installing this integration only **adds** the ESPHome tools to Home Assistant's
built-in *Home Assistant* LLM API — it does not expose them to your agent by
itself. Home Assistant's separate
**Model Context Protocol Server** integration is what serves an API's tools to
MCP clients (Claude Desktop, Claude Code, …).

1. Install and add **ESPHome MCP Bridge** (above).
2. Add the **Model Context Protocol Server** integration: **Settings → Devices &
   Services → Add Integration → Model Context Protocol Server**.
3. In its dialog, under **Control Home Assistant**, tick **Home Assistant**
   (you can leave **Assist** ticked too — it's multi-select), then **Submit**.
   The Home Assistant API is admin-only, so the MCP client must sign in as an
   admin user.
4. Point your MCP client at Home Assistant's MCP server endpoint (the MCP Server
   integration's docs give the SSE URL + token), then refresh its tool list. The
   ESPHome tools (`esphome_mcp_bridge__list_devices`, `esphome_mcp_bridge__write_yaml`,
   `esphome_mcp_bridge__compile`, …) will appear.

If the ESPHome tools don't appear, confirm the integration is loaded (check the
logs) and that the MCP Server serves the **Home Assistant** API.

> **Upgrading from v0.8 or earlier?** The integration no longer registers its
> own *ESPHome Builder* API, and the tools were renamed from `esphome_<name>` to
> `esphome_mcp_bridge__<name>`. In the MCP Server's options, tick **Home
> Assistant** instead of *ESPHome Builder*, and update any client allow-lists or
> saved prompts that name tools.

## Device Builder MCP

ESPHome Device Builder now has its own MCP server, and Home Assistant offers to
connect it (the `mcp` integration, found through add-on discovery). Its tools
cover much of what this bridge does, so the overlapping bridge tools are
**deprecated** and will be removed in a future release. While both are set up,
Home Assistant shows a Repairs notice, and the prompt tells agents to prefer
Device Builder's tools.

| Bridge tool | Device Builder replacement |
|---|---|
| `esphome_mcp_bridge__list_devices` | `list_devices` (+ `get_config_components`) |
| `esphome_mcp_bridge__read_yaml` (YAML files) | `get_config` |
| `esphome_mcp_bridge__create_config` | `create_device`, then `update_config` |
| `esphome_mcp_bridge__write_yaml` | `update_config` (refuses stale writes; keeps version history) |
| `esphome_mcp_bridge__patch_yaml` | `edit_config` (same exact-text edits, plus a hash check that refuses stale edits) |
| `esphome_mcp_bridge__add_secret` | `set_secret` (+ `list_secret_names`) |
| `esphome_mcp_bridge__validate` | `validate_config` |
| `esphome_mcp_bridge__compile` | `compile`, then `get_job` |
| `esphome_mcp_bridge__run` | `install`, then `get_job` |

The file tools stay for non-YAML files (extra file access), which Device
Builder can't edit. The bridge also keeps what Device Builder doesn't have:
`upload` without recompiling, `clean`, and `job_status` for those.

`logs` is not deprecated. Device Builder 1.30's `get_logs` covers a basic
capture (and adds MQTT logging), but it has no background capture, early stop,
text search with context, or tag exclusion. Its captures of up to 300 s also
run into the roughly 45 s cutoff of proxies such as Nabu Casa.

Before you point an agent at Device Builder's tools, be aware of these gaps:

- **No admin check.** Home Assistant doesn't restrict Device Builder's MCP
  tools to admin users, and Device Builder doesn't know which user is calling,
  so anyone whose assistant has that LLM API can flash firmware. Its
  `get_config` can also read `secrets.yaml`. Only give that API to agents and
  users you'd trust with flashing firmware.
- **No tool hints.** Device Builder declares no MCP annotations, so every one of
  its tools is reported as destructive. Clients ask before every call, and HA's
  MCP Server leaves them all out in read-only mode.

## Security

- File tools are confined to `/config/esphome`; directory traversal (`..`, `/`,
  `\`) is rejected outright.
- The tools are offered only through Home Assistant's admin-only **Home
  Assistant** LLM API, and dashboard sessions are opened as the calling user.
- `secrets.yaml` / `secrets.yml` are blocked from read, write, create, and build.
- Writes/creates/patches accept only `.yaml` / `.yml`.
- Supervisor requests use Home Assistant's own connection to the Supervisor:
  its Unix socket on 2026.12 and later (no token), or the `SUPERVISOR_TOKEN`
  injected at runtime on 2026.11. No credentials are stored.

## Repository layout

- `esphome_mcp_client/` — reusable async transport library → published to PyPI
  as **`esphome-mcp-client`** (see [PYPI_SETUP.md](PYPI_SETUP.md)).
- `custom_components/esphome_mcp_bridge/` — the Home Assistant integration
  (LLM tools platform: tool definitions + `async_get_tools`).
- `tests/` — unit tests for the client library.

## Development

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
ruff check esphome_mcp_client tests
pytest                                   # unit tests (fast)
pip install esphome                      # only needed for the lines below
pytest tests/integration -m integration  # smoke tests vs a real dashboard
```

## Testing approach

Two layers, both deliberately avoiding fakes of the things most likely to drift:

**Unit tests run against a real in-process `aiohttp` server, not a mocking
library.** We originally used [`aioresponses`](https://github.com/pnuckowski/aioresponses),
but `aiohttp` 3.12 added a required `stream_writer` argument to `ClientResponse`
that aioresponses doesn't pass — and there is no fixed release. Worse, it passed
locally (our dev venv happened to pin an older `aiohttp` transitively) and only
failed in CI on the latest `aiohttp`. A mock that reimplements `aiohttp`'s
internals can silently fall out of sync with `aiohttp`; a tiny real server
(`tests/conftest.py`) cannot. So we serve canned responses from an actual
`aiohttp.web` app on a loopback port and exercise the real client against it.

**Integration smoke tests run against a real `esphome dashboard`**
(`tests/integration/`), launched on a temp config dir, exercising the REST
endpoints and the WebSocket spawn protocol end to end. They auto-skip when
ESPHome isn't installed, so the unit run is unaffected.

### Detecting upstream API drift

The dashboard protocol is an external contract ESPHome controls, so we watch it
actively rather than waiting for user reports:

- **Scheduled smoke workflow** ([`smoke-test.yml`](.github/workflows/smoke-test.yml))
  runs the integration tests weekly across the **stable / beta / dev** ESPHome
  channels. If ESPHome changes the API, a build goes red before users hit it.
  (The `dev` channel is allowed-failure; `compile` is gated behind a manual
  dispatch as it downloads a full toolchain.)
- **Defensive client logging** — `DashboardClient.inventory()` logs a warning if
  the `/devices` response loses its expected shape, and `version()` surfaces the
  dashboard's ESPHome version, so drift becomes a visible log line for triage.

## License

MIT © Justin Rigling
