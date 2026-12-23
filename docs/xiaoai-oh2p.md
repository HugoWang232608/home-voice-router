# Optional: XiaoAI OH2P voice front end

Home Voice Router is independent of the speaker. Any client that sends OpenAI
Chat Completions requests with a Bearer token can drive it.

This short guide describes one known setup:

```text
XiaoAI OH2P speaker
  xiaoai-agent  ── ASR ──►  /v1/chat/completions  ──►  Home Voice Router
       ▲                         Bearer token                │
       └──────────── TTS ◄─────────────────────────────── HA-MCP ──► Home Assistant
```

## Speaker-side agent

Use the upstream [xiaoai-agent](https://github.com/stevenjoezhang/xiaoai-agent)
project. Do not redistribute Xiaomi firmware, patched images, or vendor
binaries from this repository. Check the upstream license and your local legal
requirements before modifying a speaker.

The speaker's `agent.yaml` points at the Router:

```yaml
llm:
  protocol: open_ai_chat
  base_url: http://<router-lan-ip>:8770/v1
  api_key: <router-bearer-token>
  model: home-voice-router
  timeout_s: 28

agent:
  timezone: Asia/Shanghai
  weather:
    qweather_url: https://<qweather-host>/v7/weather/3d?key=<api-key>&location={location}&lang=zh
    default_location: '116.39,39.91'
```

Keep `agent.yaml` at mode `600` and never commit it; it contains the Router
token and optional weather key. The Router accepts the native tools
`get_weather`, `get_current_time`, and `end_conversation` from the front end.
Weather queries can therefore use the speaker's native tool while sensor
groups still use Home Assistant's QWeather sensors.

## Optional capture tuning

The upstream speaker agent exposes `capture.silence_ms` in `agent.yaml`. A
value such as `800` ends a turn after roughly 0.8 seconds of silence; the
default is typically `1500`. Changing it requires restarting the speaker
agent. If you regenerate `agent.yaml` from a template, re-apply your local
capture and weather settings.

## Offline preview and logs

```bash
cd home-voice-router
python main.py --check
python main.py --explain '查下天气预报'
```

`--explain` never calls the model or changes a device. For live troubleshooting,
inspect the Router process log for `WEB_TOOL_ERROR`, `WEB_MIXED_TOOL_CALLS`,
or HTTP 4xx/5xx messages.
