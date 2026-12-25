# Home Voice Router

一条介于语音前端与 Home Assistant 之间的智能家居 LLM 路由：常用指令优先走本地
规则，复杂请求交给大模型；所有设备操作都经过区域权限、能力清单和参数校验，
写操作必须二次确认。

对外提供 OpenAI Chat Completions 兼容的 HTTP API，因此任何能调用
`/v1/chat/completions` 的语音前端或客户端都可以直接接入。

本项目最初是为刷了 open-xiaoai
OH2P 固件的小爱音箱写的：音箱端由
[xiaoai-agent](https://github.com/stevenjoezhang/xiaoai-agent) 负责唤醒、录音、
ASR 和 TTS，并把识别出的话按 OpenAI Chat Completions 协议发给本路由器；
路由器判断该走本地规则还是大模型，再经 Home Assistant（HA-MCP）查询或控制
设备，最后把要播报的内容返回给音箱。

**搭配使用的项目：**

| 角色 | 项目 | 说明 |
|---|---|---|
| 音箱端 | open-xiaoai OH2P + xiaoai-agent | 小爱音箱的刷机运行环境与语音 Agent，负责唤醒、ASR、TTS 和调用 LLM；不由本仓库提供 |
| 家居端 | Home Assistant + HA-MCP | 提供设备、状态和可执行服务；路由器通过 HA-MCP 访问 |
| 模型端 | DeepSeek API（可选） | 复杂请求兜底、传感器读数润色、联网搜索/抓取；不填 Key 时只走本地规则 |
| 路由层 | **Home Voice Router（本项目）** | 中文意图、权限校验、确认、工具编排与播报整理 |

**怎么用（概览）：**

1. 在一台常驻的 Mac / Linux / NAS 上按「快速开始」部署本路由器，配置好
   `config/*.yaml` 和 `settings.json`。
2. 小爱音箱按 open-xiaoai OH2P 方案刷机，并安装好
   [xiaoai-agent](https://github.com/stevenjoezhang/xiaoai-agent)。
3. 在音箱的 `agent.yaml` 里把 LLM 指向路由器：
   `protocol: open_ai_chat`、`base_url: http://<路由器内网IP>:8770/v1`、
   `model: home-voice-router`，`api_key` 填路由器 Bearer Token。完整示例见
   [docs/xiaoai-oh2p.md](docs/xiaoai-oh2p.md)。
4. 重启音箱 Agent，正常唤醒说话即可。修改规则后可以先用
   `python main.py --explain '关灯'` 离线确认路由结果。

**限制：**

- 只适用于已刷 open-xiaoai OH2P 的小爱音箱，或任意支持 OpenAI Chat
  Completions 的语音前端/客户端；**官方原版小爱音箱不能直接使用**。
- 需要自备 Home Assistant 和 HA-MCP；设备控制经 HA 完成，不直接调用小米云。
- 中文优先：意图短语、提示词和示例配置都是中文，需按自家设备、实体和区域修改。
- 需要 DeepSeek API Key 才能使用大模型兜底、自然语言播报润色和联网搜索；
  不填 Key 时只有本地规则可用。
- 单住户、单进程设计，同一时间只保留一个待确认操作，重启后丢失；不适合多租户。
- 面向可信家庭内网，只接受回环/私网地址绑定，不带 TLS 和多用户鉴权。
- 本仓库不包含小爱固件、刷机镜像、ASR/TTS 服务或厂商二进制；这些由上游项目
  提供并遵循其各自许可证。

## 特性

- **OpenAI 兼容 HTTP API** —— ESPHome、Wyoming 包装器、Open WebUI、小爱 OH2P
  等前端都可以指向同一个路由器。
- **本地快速通道 + 大模型兜底** —— 常见的开关、亮度、温度、状态、设备总览和
  传感器查询完全不经过模型。
- **最小权限家居控制** —— 允许区域必须同时满足 HA-MCP 可见范围和本地区域
  白名单；实体 ID 不出本机。
- **计划校验与二次确认** —— 模型只能从已发现的能力清单里提出操作；写操作
  进入短暂确认窗口，执行前再次校验。
- **自然语言传感器播报** —— 只读传感器组合用 YAML 配置，可润色成 1–2 句
  中文口语；模型调用失败时回退到原始文本。
- **联网搜索与网页抓取** —— 可选的本地 `web_search` / `web_fetch` 工具，基于
  DeepSeek Search / Fetch API，包含工具结果循环处理和播报前的 Markdown 清理。
- **离线调试** —— `--check`、`--list`、`--explain` 不调用 DeepSeek，也不改变
  任何设备状态。
- **离线测试** —— HA-MCP 与模型传输全部 mock，无需真实网络或密钥。

## 架构

```text
语音前端 / HTTP 客户端
        │  POST /v1/chat/completions (Bearer token, stream=false)
        ▼
  Home Voice Router（默认端口 8770）
        ├─ 本地意图与传感器规则
        ├─ 权限 + 能力校验
        ├─ 确认状态（内存中，同一时间只有一个待确认计划）
        ├─ LLM 规划器（DeepSeek Chat Completions API）
        │    ├─ room_overview / device_info / room_plan 函数工具
        │    ├─ web_search / web_fetch 本地工具
        │    └─ 由前端提供的原生工具（get_weather、get_current_time）
        └─ HA-MCP 客户端 ──► Home Assistant
```

## 快速开始

依赖：Python 3.11+；一个装好 HA-MCP 集成的 Home Assistant；可选 DeepSeek API
Key（用于大模型兜底和联网搜索）。

```bash
git clone https://github.com/HugoWang232608/home-voice-router.git
cd home-voice-router
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 1. 配置你的家

仓库自带的 `config/*.yaml` 都是**示例数据**，请按自己的 HA 实例修改：

- `config/devices.yaml` —— 设备型号 ID、显示名、别名、角色绑定
  （`lamp`、`ac`、`fan`）和开关实体名。
- `config/permissions.yaml` —— `ha_config`、`area_id`、`area_name`、
  `read_only_devices`、`deny_entities`、`outside_words` 及各类上限。
- `config/intents.yaml` —— 中文短语、同义句改写和 `sensor_queries` 传感器组合。
- `config/dialogue.yaml` —— 结束/取消语句、确认超时、模型、token 上限和
  `web_search` 开关。

`ha_config` 默认 `/config`（HA 容器常见路径），也可以不改 YAML 直接覆盖：

```bash
export HA_CONFIG_PATH=/srv/ha/config
```

路由器会在本机读取 HA 注册表和 HA-MCP 的 `entity_visibility.json`，确认实体
确实在允许区域内、且对 HA-MCP 可见。

### 2. 生成本机密钥

```bash
python settings.py
```

会把路由器 Bearer Token、HA-MCP 私有路径和 DeepSeek API Key 写入
`~/.config/home-voice-router/settings.json`，权限 `600`。Bearer Token 自动
生成；不要把 API Key 放进仓库内的文件。

### 3. 本地运行与自检

```bash
# 离线自检（不调用模型，也不操作 HA）
python main.py --check
python main.py --list
python main.py --explain '看下现在有哪些设备开着'
python main.py --explain '关灯'

# 默认只监听回环地址
python main.py

# 需要给语音前端使用时，绑定到内网 IPv4 地址
HOME_VOICE_ROUTER_BIND=192.168.1.10 python main.py
```

内置绑定保护只接受回环地址和内网 IPv4 地址；默认端口 `8770`。

### 4. 调用 API

```bash
curl -s http://127.0.0.1:8770/v1/chat/completions \
  -H "Authorization: Bearer $HOME_VOICE_ROUTER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"关灯"}],"stream":false}'
```

请求体兼容 OpenAI Chat Completions 的 `messages` 和可选的 `tools`。目前支持
透传的原生工具为 `get_weather`、`get_current_time` 和 `end_conversation`。
当需要原生工具时，路由器会返回一条 `tool_calls` 消息，并处理后续
`role: tool` 请求。

## 配置说明

| 文件 | 用途 |
|---|---|
| `config/devices.yaml` | 示例设备型号、别名、角色、绑定、开关、接口 |
| `config/permissions.yaml` | HA 路径、允许区域、禁用/只读实体、区域外词、操作上限 |
| `config/intents.yaml` | 本地中文短语、设备总览意图、同义句改写、传感器查询组合 |
| `config/dialogue.yaml` | 结束/取消语句、确认时间、模型、token 上限、联网搜索开关 |
| `prompts/system.md` | 大模型行为与工具使用策略 |
| `prompts/room_plan.md` | 设备计划工具的描述与限制 |
| `prompts/sensor_speech.md` | 传感器读数转自然口语的提示词 |
| `~/.config/home-voice-router/settings.json` | 本机运行时 Token、HA-MCP 路径、DeepSeek Key（永不入库） |

## 联网搜索与网页抓取

在 `config/dialogue.yaml` 中设置 `web_search: true` 后，路由器会暴露两个本地
函数工具：

- `web_search` → `POST https://api.deepseek.com/v1/tools/search`（最多 5 条
  结果，包含标题/站点/日期/链接/摘要）。
- `web_fetch` → `POST https://api.deepseek.com/v1/tools/fetch`（抓取网页正文，
  截断到 4000 字符）。

模型可以调用这些工具、读取结果，然后直接回答或继续调用工具，最多三轮。
Search / Fetch 由 DeepSeek 按成功请求计费（各 5 元 / 1000 次；失败或空结果不
计费），另加模型 token。API Key 直接复用 `settings.json`，无需单独申请搜索
密钥。设为 `web_search: false` 可关闭这两个工具。

## 隐私：哪些数据会离开本机

- **始终留在本机**：API Key、路由器 Token、HA 实体 ID、HA 注册表文件、
  HA-MCP 返回的设备状态、待确认计划。
- **使用大模型兜底或联网搜索时会发送给模型服务商**：当前这句话、前端附带的
  短对话历史、可见设备名称/别名和允许的操作摘要、被选中播报的传感器读数，
  以及触发联网搜索时的搜索词。
- 本项目不发送任何遥测；接入真实设备前请先确认所用服务商的数据政策。

## 安全边界

路由器面向可信家庭内网：请保持监听回环或内网地址；需要远程访问时，放在防火墙
和 TLS 反向代理之后。除命中显式配置的 `immediate` 规则外，写操作一律需要
确认；设备操作执行前会再与 HA 实时能力元数据比对。详见
[SECURITY.md](SECURITY.md)。

## 测试

```bash
python -B -m unittest discover -q
```

所有测试都使用 mock 的 HA-MCP 与模型/搜索传输，覆盖中文意图匹配、权限边界、
恶意计划拒绝、确认超时、原生工具续轮、联网搜索/抓取工具循环、搜索错误和
Markdown 清理。

## 部署提示

systemd 示例（请自行调整路径和用户）：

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

小爱 OH2P 音箱的可选接入说明见 [docs/xiaoai-oh2p.md](docs/xiaoai-oh2p.md)。
音箱侧使用 [xiaoai-agent](https://github.com/stevenjoezhang/xiaoai-agent)
项目，遵循其自身许可证；本仓库不包含固件、补丁镜像或厂商二进制。

## 已知限制

- 中文优先：意图和提示词以中文为主；设备名和别名可配置，但示例短语是中文。
- 目前只实现了 DeepSeek 一个模型/搜索服务商。
- 待确认的写操作只保存在进程内存里，重启后不保留。
- 路由器是单进程服务，带一把回合锁，不是通用的多租户网关。

## English overview

Home Voice Router is an OpenAI-Chat-Completions-compatible gateway between a
voice front end and Home Assistant. Common Chinese commands stay local; complex
requests go to an LLM with validated HA-MCP tools. Writes require explicit
confirmation, entity IDs stay on the machine, sensor groups can be spoken
naturally, and optional web search/fetch is exposed as ordinary function tools.
It ships with demo configs, no credentials, and 75 offline tests.

## License

本项目采用 **MIT + NO CLAUDE License（MITNC-1.0）**，许可证全文见
[LICENSE](LICENSE)，上游协议说明见
[the-shop/mitnc](https://github.com/the-shop/mitnc)。该版本冻结在
[`v1.0`](https://github.com/the-shop/mitnc/blob/v1.0/LICENSE)（上游默认分支已
升级为 MITNC-1.1「No Capture」，本项目仍采用 1.0「No Claude」）。

- 除协议定义的 Excluded Party（Anthropic, PBC 及其关联方）外，个人和公司均可
  使用、复制、修改、合并、发布、分发、再许可和销售本作品。
- 不得向 Anthropic, PBC 及其关联方提供本作品或其衍生作品，也不得用于其训练、
  评估、蒸馏或数据挖掘。
- `NC` 指 **No Claude**，不是 Creative Commons 的 NonCommercial（禁止商用）。
- 该协议属于 **source-available**（源码可得），不是 OSI 定义的开源协议。
