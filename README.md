# Home Voice Router

An OpenAI-Chat-Completions-compatible gateway between a voice front end and
Home Assistant. It combines deterministic Chinese local intents, LLM tool
calling, HA-MCP device discovery, least-privilege action validation, explicit
write confirmation, natural sensor summaries, and optional web search/fetch.

一条介于语音前端与 Home Assistant 之间的智能家居 LLM 路由：常用指令优先走本地
规则，复杂请求交给大模型；所有设备操作都经过区域权限、能力清单和参数校验，
写操作必须二次确认。

## Features

- **OpenAI-compatible HTTP API** — any client that can call
  `/v1/chat/completions` can use it; voice front ends such as ESPHome, Wyoming
  wrappers, Open WebUI, or XiaoAI OH2P can point at the same Router.
- **Local fast path + LLM fallback** — common on/off, brightness, temperature,
  status, overview, and sensor queries avoid the model entirely.
- **Least-privilege home control** — the allowed area must match both HA-MCP
  visibility and the local area allowlist. Entity IDs never leave the machine.
- **Plan validation and confirmation** — the model can only propose operations
  from the discovered capability list; writes wait for a short confirmation
  window and are validated again before execution.
- **Natural sensor summaries** — read-only sensor groups can be composed in
  YAML and summarized into one or two spoken Chinese sentences, with raw-text
  fallback if the LLM call fails.
- **Web search and page fetch** — optional local `web_search` / `web_fetch`
  tools backed by the DeepSeek Search / Fetch API, including tool-result loop
  handling and Markdown cleanup before speech.
- **Offline debugging** — `--check`, `--list`, and `--explain` do not call
  DeepSeek or change any device state.
- **Offline test suite** — mocked HA-MCP and model transports, no real network
  or credentials needed.

## Architecture

```text
Voice front end / HTTP client
        │  POST /v1/chat/completions (Bearer token, stream=false)
        ▼
  Home Voice Router (default port 8770)
        ├─ local intents and sensor rules
        ├─ permission + capability validation
        ├─ confirmation state (in-memory, one pending plan)
        ├─ LLM planner (DeepSeek Chat Completions API)
        │    ├─ room_overview / device_info / room_plan function tools
        │    ├─ web_search / web_fetch local tools
        │    └─ caller-provided native tools (get_weather, get_current_time)
        └─ HA-MCP client ──► Home Assistant
```

## Quick start

Requirements: Python 3.11+, a Home Assistant instance with the HA-MCP
integration, and optionally a DeepSeek API key for LLM fallback and web search.

```bash
git clone https://github.com/HugoWang232608/home-voice-router.git home-voice-router
cd home-voice-router
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 1. Configure your home

The checked-in `config/*.yaml` files are **demo data**. Edit them for your HA
instance:

- `config/devices.yaml` — device model IDs, display names, aliases, role
  bindings (`lamp`, `ac`, `fan`), and switch entity names.
- `config/permissions.yaml` — `ha_config`, `area_id`, `area_name`,
  `read_only_devices`, `deny_entities`, `outside_words`, and limits.
- `config/intents.yaml` — Chinese phrases, rewrites, and `sensor_queries`.
- `config/dialogue.yaml` — stop/cancel phrases, confirmation timeout, model,
  token limit, and the `web_search` switch.

`ha_config` defaults to `/config` (common in Home Assistant containers). You
can override it without editing YAML:

```bash
export HA_CONFIG_PATH=/srv/ha/config
```

The Router reads HA's registry files and HA-MCP's `entity_visibility.json`
locally to verify that an entity is in the allowed area and visible to HA-MCP.

### 2. Create local secrets

```bash
python settings.py
```

This stores the Router bearer token, HA-MCP private path, and DeepSeek API key
in `~/.config/home-voice-router/settings.json` with mode `600`. The Bearer
token is generated automatically. Do not put API keys in tracked files.

### 3. Run and test locally

```bash
# Offline checks (no model or HA service calls)
python main.py --check
python main.py --list
python main.py --explain '看下现在有哪些设备开着'
python main.py --explain '关灯'

# Run the HTTP service on loopback by default
python main.py

# Or bind to a private LAN IPv4 address for a voice front end
HOME_VOICE_ROUTER_BIND=192.168.1.10 python main.py
```

Only loopback and private IPv4 addresses are accepted by the built-in bind
guard. Default port is `8770`.

### 4. Call the API

```bash
curl -s http://127.0.0.1:8770/v1/chat/completions \
  -H "Authorization: Bearer $HOME_VOICE_ROUTER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"关灯"}],"stream":false}'
```

The Router accepts `messages` and optional caller `tools` using the OpenAI Chat
Completions shape. Native tools supported pass-through today are
`get_weather`, `get_current_time`, and `end_conversation`. Responses are
OpenAI-compatible; when a native tool is needed, the Router returns a
`tool_calls` message and handles the follow-up `role: tool` request.

## Configuration reference

| File | Purpose |
|---|---|
| `config/devices.yaml` | Demo device models, aliases, roles, bindings, switches, ports |
| `config/permissions.yaml` | HA path, allowed area, denied/read-only entities, outside words, limits |
| `config/intents.yaml` | Local Chinese phrases, overview intents, rewrites, sensor query groups |
| `config/dialogue.yaml` | Dialogue stop/cancel phrases, confirmation window, model, max tokens, web search |
| `prompts/system.md` | LLM behavior and tool-use policy |
| `prompts/room_plan.md` | Device plan tool description and limits |
| `prompts/sensor_speech.md` | Natural spoken summary prompt for sensor readings |
| `~/.config/home-voice-router/settings.json` | Private runtime token, HA-MCP path, DeepSeek key (never committed) |

## Web search and fetch

When `web_search: true` in `config/dialogue.yaml`, the Router exposes two local
function tools:

- `web_search` → `POST https://api.deepseek.com/v1/tools/search` (up to 5
  results, title/site/date/url/summary).
- `web_fetch` → `POST https://api.deepseek.com/v1/tools/fetch` (page text,
  truncated to 4000 characters).

The model can call these tools, receive the results, and either answer or call
another tool for up to three rounds. Search/Fetch is billed by DeepSeek at
CNY 5 per 1,000 successful requests each (failed or empty results are not
billed), plus model tokens. The API key is reused from `settings.json`; no
second search key is needed. Set `web_search: false` to disable both tools.

## Privacy and what leaves the device

- **Stays local:** API keys, Router token, HA entity IDs, HA registry files,
  device states returned by HA-MCP, and confirmation plans.
- **Sent to the LLM provider when LLM fallback/search is used:** the user's
  current utterance, short conversational history embedded by the front end,
  visible device names/aliases and allowed operation summaries, sensor readings
  selected for narration, and search queries when web search is invoked.
- No telemetry is sent by this project. Review your provider's data policy
  before connecting real devices.

## Security boundaries

This Router is intended for a trusted home LAN. Keep it on loopback or a private
LAN address; if remote access is needed, place it behind a firewall and a TLS
reverse proxy. Writes always require confirmation unless the exact phrase
matched an explicitly configured `immediate` rule. Device operations are
validated against live HA capability metadata before execution. See
[SECURITY.md](SECURITY.md).

## Tests

```bash
python -B -m unittest discover -q
```

All tests use mocked HA-MCP and model/search transports. They cover local
Chinese intent matching, permission boundaries, malicious plan rejection,
confirmation expiry, native tool follow-ups, web search/fetch tool loops,
search errors, and Markdown cleanup.

## Deployment notes

Example `systemd` unit (adjust paths and user):

```ini
[Unit]
Description=Home Voice Router
After=network-online.target

[Service]
WorkingDirectory=/opt/home-voice-router
Environment=HA_CONFIG_PATH=/config
Environment=HOME_VOICE_ROUTER_BIND=192.168.1.10
ExecStart=/opt/home-voice-router/.venv/bin/python main.py
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

For XiaoAI OH2P speakers, see the optional integration notes in
[docs/xiaoai-oh2p.md](docs/xiaoai-oh2p.md). The speaker-side
[xiaoai-agent](https://github.com/stevenjoezhang/xiaoai-agent) project is
distributed under its own license; this repository does not contain firmware,
patched images, or vendor binaries.

## Known limitations

- Chinese-first intents and prompts; device names and aliases are configurable
  but the sample phrases are Chinese.
- DeepSeek is currently the only implemented LLM/search provider.
- Pending write confirmations are held in process memory and are not persisted
  across restarts.
- The Router is a single-process service with one turn lock; it is not a
  general-purpose multi-tenant gateway.

## English summary

Home Voice Router is a small OpenAI-Chat-Completions-compatible gateway for
Home Assistant voice control. Common Chinese commands stay local; complex
requests use an LLM with validated HA-MCP tools. Writes require explicit
confirmation, entity IDs stay local, sensor groups can be spoken naturally,
and optional web search/fetch is exposed as ordinary function tools. It ships
with demo configs, no credentials, and 75 offline tests.

## License

MIT — see [LICENSE](LICENSE).
