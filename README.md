# Home Voice Router

用小爱音箱控制 Home Assistant 设备、预约定时任务、查询天气和联网搜索。
可以在电脑或已配对的手机上打开 Web 控制台，管理任务和偏好、预览指令、查看识别统计和对话记录。

对外提供 OpenAI Chat Completions 兼容的 HTTP API，支持通过
`/v1/chat/completions` 接入使用 Bearer Token 和非流式请求的语音前端。

本项目最初是为刷了 open-xiaoai
OH2P 固件的小爱音箱写的。音箱端由
[xiaoai-agent](https://github.com/stevenjoezhang/xiaoai-agent) 负责唤醒、录音、
调用语音识别（ASR）和语音合成（TTS），并把识别出的话按 OpenAI Chat Completions 协议发给本路由器。
路由器优先匹配本地规则，按需查询或控制 Home Assistant 设备，也可调用大模型。
[查看从提问到播报的流程图](#从提问到播报)。

## 控制台预览

电脑端的运行概览可以查看 Router 和语音识别服务是否在线，也能按请求类型和响应耗时排查问题。以下截图均使用演示数据。

![电脑端运行概览，展示服务状态、接入设备、待执行任务、请求耗时曲线和路由分布](docs/screenshots/overview.jpg)

[完成手机配对](docs/admin.md#让手机访问)后，可以在同一局域网内管理定时任务和偏好。
还可以在「指令调试」中试一遍「打开空调」和「再降一度」，看看路由器如何理解第二句话。预览不会操作设备。点击下图可查看大图。

| 定时任务 | 长期记忆 | 指令调试 |
| :---: | :---: | :---: |
| [![手机端新建定时任务](docs/screenshots/mobile-tasks.jpg)](docs/screenshots/mobile-tasks.jpg) | [![手机端查看和编辑本机偏好](docs/screenshots/mobile-memory.jpg)](docs/screenshots/mobile-memory.jpg) | [![手机端预览连续对话的路由结果](docs/screenshots/mobile-preview.jpg)](docs/screenshots/mobile-preview.jpg) |

## 搭配使用的项目

| 角色 | 项目 | 说明 |
|---|---|---|
| 音箱端 | open-xiaoai OH2P + xiaoai-agent | 小爱音箱的刷机运行环境与语音 Agent，负责唤醒、ASR、TTS 和调用 LLM。不由本仓库提供 |
| 语音识别 | [可选 ASR 服务](asr/README.md) | 本地 Qwen3-ASR、DeepSeek 或阿里云百炼。可沿用前端已有的识别服务 |
| 家居端 | Home Assistant + HA-MCP | 提供设备、状态和可执行服务。路由器通过 HA-MCP 访问 |
| 对话模型 | DeepSeek API（可选） | 复杂请求兜底、传感器读数润色、联网搜索/抓取。不填 Key 时只走本地规则 |
| 路由层 | **Home Voice Router（本项目）** | 中文意图、权限校验、确认、工具编排与播报整理 |

## 使用流程

1. 在一台常驻的 Mac / Linux / NAS 上按「快速开始」部署本路由器，配置好
   `config/*.yaml` 和 `settings.json`。
2. 小爱音箱按 open-xiaoai OH2P 方案刷机，并安装好
   [xiaoai-agent](https://github.com/stevenjoezhang/xiaoai-agent)。
3. 在音箱的 `agent.yaml` 里配置路由器连接。使用
   `protocol: open_ai_chat`、`base_url: http://<路由器内网IP>:8770/v1`、
   `model: home-voice-router`，`api_key` 填路由器 Bearer Token。完整示例见
   [docs/xiaoai-oh2p.md](docs/xiaoai-oh2p.md)。
4. 重启音箱 Agent，正常唤醒说话即可。修改规则后可以先用
   `python main.py --explain '关灯'` 离线确认路由结果。
5. 可选运行 `python admin.py`，在同一台电脑上访问 [Web 控制台](http://127.0.0.1:8771/)。
   手机访问默认关闭，首次使用请按[后台与手机配对指南](docs/admin.md)操作。

## 使用限制

- 只适用于已刷 open-xiaoai OH2P 的小爱音箱，或任意支持 OpenAI Chat
  Completions 的语音前端/客户端。**官方原版小爱音箱不能直接使用**。
- 需要自备 Home Assistant 和 HA-MCP。设备控制经 HA 完成，不直接调用小米云。
- 意图短语、提示词和示例配置都是中文，需按自家设备、实体和区域修改。
- 需要 DeepSeek API Key 才能使用大模型兜底、自然语言播报润色和联网搜索。
  不填 Key 时只有本地规则可用。
- 单住户、单进程设计，同一时间只保留一个待确认操作，重启后丢失。不适合多租户。
- 语音 API 使用 HTTP，仅供可信内网使用。手机管理使用独立的 HTTPS 入口。
  同一实例共享任务、偏好和设备权限，没有独立的家庭成员账号。
- 本仓库不包含小爱固件、刷机镜像、TTS 服务、模型权重或厂商二进制。这些由上游项目
  提供并遵循其各自许可证。

## 试着这样说

| 场景 | 示例 | 处理方式 |
|---|---|---|
| 设备控制 | “打开空调”“挂灯亮度调到百分之四十” | 先核对权限，写入后尝试回读状态 |
| 连续对话 | “空调调到 26 度” → “再降半度” | 从最近的用户消息识别目标，再读取 HA 的当前设置 |
| 定时任务 | “明早八点打开空调”“每周一三五晚上八点开风扇” | 先登记本机任务，到点再核对设备和执行 |
| 查询和取消 | “有哪些定时任务”“取消一号定时任务” | 可用设备名、时间或编号筛选 |
| 长期记忆 | “记住我喜欢空调二十六度”“把空调调到我喜欢的温度” | 保存和应用分别触发 |
| 天气和环境 | “查下天气预报”“明天天气怎么样”“房间气候” | [批量读取传感器](docs/usage.md#天气和批量查询)，优先使用本地天气数据 |
| 音乐助手（可选） | “放点音乐”“播放收藏”“下一首”“停止播放” | 从 [Songloft 本地歌单](docs/usage.md#songloft-音乐助手) 点歌，控制智能音箱播放、暂停和停止 |
| 本地报时 | “今天几号，星期几，现在几点了” | 读取主机时钟，按北京时间回答 |
| 联网搜索 | “今天有什么科技新闻”“联网查一下 Python 最新稳定版” | 直接检索常见公开问题，其他问题由模型按需调用搜索工具 |
| 新闻追问 | “第二条详细说说” → “来源呢” | 按刚才的播报顺序选择条目，沿用检索资料 |
| 结束对话 | “没事啦”“不用了，谢谢” | 整句匹配，支持的前端会收到结束会话请求 |

设备控制优先匹配本地规则。复杂请求只向模型提供本轮需要的工具，家居操作和联网搜索分开处理。
执行计划经过区域、可见性、设备能力和参数校验。默认只有 `permissions.yaml` 的
`immediate` 列表中的本地动作可跳过语音确认。详见[控制规则与维护](docs/usage.md)。

## 架构

### 从提问到播报

音箱先把录音交给语音识别服务，再将文字发到 Router 的 `POST /v1/chat/completions`。
文字客户端可以跳过识别，直接请求同一接口。下图展示四种常见路径。

```mermaid
flowchart TD
    voice["音箱调用语音识别服务"] -->|识别文本| route(["Router 判断请求类型"])
    client["文字客户端"] -->|直接提问| route
    route -->|现在几点| clock["读取主机时钟"]
    route -->|今天天气| weather["通过 HA-MCP<br/>读取天气传感器"]
    route -->|打开空调| check["校验权限和参数<br/>按需等待确认"]
    route -->|复杂问题| model["DeepSeek（可选）"]
    model -->|候选操作| check
    check -->|允许执行| device["通过 HA-MCP 控制设备<br/>按需回读状态"]
    clock --> reply(["Router 返回文字回复"])
    weather --> reply
    device --> reply
    model -->|问答或检索结果| reply
    reply --> speech["音箱合成语音并播报"]
    reply --> screen["文字客户端显示结果"]
    classDef router fill:#0F766E,stroke:#115E59,color:#FFFFFF
    classDef home fill:#E0F2FE,stroke:#0284C7,color:#0C4A6E
    classDef optional fill:#F3E8FF,stroke:#9333EA,color:#581C87
    classDef endpoint fill:#F1F5F9,stroke:#64748B,color:#1E293B
    class voice,client,speech,screen,clock endpoint
    class route,reply router
    class weather,check,device home
    class model optional
```

- **查天气**时，如果[七项传感器读数](docs/usage.md#天气和批量查询)齐全且格式匹配，Router 直接组织播报，无需调用模型。
- **控制设备**时，模型只能提出操作建议。Router 会检查设备、权限和参数，按[确认规则](docs/usage.md#语音确认与回读)决定是否等待用户确认。联网搜索无法调用设备工具。

<details>
<summary>展开查看组件、端口和工具名称</summary>

```text
语音前端 / HTTP 客户端
        │  POST /v1/chat/completions (Bearer token, stream=false)
        ▼
  Home Voice Router（默认端口 8770）
        ├─ 本地意图与传感器规则
        ├─ Songloft 本地曲库与智能音箱插件（可选）
        ├─ 权限 + 能力校验
        ├─ 短期对话与一次性确认（内存）
        ├─ 定时调度与显式偏好（SQLite）◄── Web 控制台（可选，独立进程）
        ├─ LLM 规划器（DeepSeek Chat Completions API）
        │    ├─ room_overview / device_info / room_plan 函数工具
        │    ├─ web_search / web_fetch 本地工具
        │    └─ 由前端提供的原生工具（get_weather、get_current_time）
        └─ HA-MCP 客户端 ──► Home Assistant
```

</details>

## 快速开始

准备 Python 3.11+、macOS 或 Linux，以及已安装 HA-MCP 的 Home Assistant。
Router 需要读取 HA 配置目录，并通过本机 `127.0.0.1:9584` 访问 HA-MCP。
使用大模型或联网功能时再配置 DeepSeek API Key。

```bash
git clone https://github.com/HugoWang232608/home-voice-router.git
cd home-voice-router
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 1. 配置你的家

仓库自带的 `config/*.yaml` 都是**示例数据**，请按自己的 HA 实例修改。

- `config/devices.yaml` —— 设备型号 ID、显示名、别名、角色绑定
  （`lamp`、`ac`、`fan`）和开关实体名。
- `config/permissions.yaml` —— `ha_config`、`area_id`、`area_name`、
  `read_only_devices`、`deny_entities`、`outside_words` 及各类上限。
- `config/intents.yaml` —— 中文短语、同义句改写和 `sensor_queries` 传感器组合。
- `config/dialogue.yaml` —— 结束语、语音确认、模型、Token 上限、本机记忆和联网搜索。

`ha_config` 默认 `/config`（HA 容器常见路径），也可以不改 YAML 直接覆盖。

```bash
export HA_CONFIG_PATH=/srv/ha/config
```

路由器会在本机读取 HA 注册表和 HA-MCP 的 `entity_visibility.json`，确认实体
确实在允许区域内、且对 HA-MCP 可见。请确保 HA-MCP 已启用并强制执行可见性限制，
并将目标区域加入允许列表。暂时没有对应传感器时，从 `sensor_queries` 中删掉未使用的示例组合。
若全部删除，请保留空映射 `sensor_queries: {}`。
`--check` 会报告绑定、字段缺失和重名问题。

### 2. 生成本机密钥

```bash
python settings.py
```

会把路由器 Bearer Token、HA-MCP 私有路径和 DeepSeek API Key 写入
`~/.config/home-voice-router/settings.json`，权限 `600`。Bearer Token 自动
生成。不要把 API Key 放进仓库内的文件。

### 3. 本地运行与自检

```bash
# 离线自检（不调用模型，也不操作 HA）
python main.py --check
python main.py --list
python main.py --explain '看下现在有哪些设备开着'
python main.py --explain '关灯'
python main.py --explain '明早八点打开空调'
python main.py --schedules

# 以下两种启动方式选一种。默认只监听回环地址
python main.py

# 需要给语音前端使用时，绑定到内网 IPv4 地址
HOME_VOICE_ROUTER_BIND=192.168.1.10 python main.py
```

内置绑定保护只接受回环地址和内网 IPv4 地址。默认端口 `8770`。

### 4. 调用 API

将本机 `settings.json` 中的 `token` 安全地提供给调用端，下面的示例假定它已保存在环境变量
`HOME_VOICE_ROUTER_TOKEN` 中。示例使用只读请求，地址对应默认的回环监听。

```bash
curl -s http://127.0.0.1:8770/v1/chat/completions \
  -H "Authorization: Bearer $HOME_VOICE_ROUTER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"有哪些设备"}],"stream":false}'
```

请求体兼容 OpenAI Chat Completions 的 `messages` 和可选的 `tools`。目前支持
透传的原生工具为 `get_weather`、`get_current_time` 和 `end_conversation`。
当需要原生工具时，路由器会返回一条 `tool_calls` 消息，并处理后续
`role: tool` 请求。

### 5. 可选的 Web 控制台

在项目目录中另开终端，使用相同的虚拟环境、系统用户和 HA 配置目录。

```bash
source .venv/bin/activate
python admin.py
```

| 入口 | 默认地址 | 访问条件 |
|---|---|---|
| 语音 API | `http://127.0.0.1:8770/v1` | Router Bearer Token |
| 本机管理 | `http://127.0.0.1:8771/` | 同一系统用户的本机浏览器，需安装 `lsof` |
| 手机管理 | `https://<主机私网 IPv4>:8772/` | 配置私网地址、在本机开启、核对证书并配对 |

启用 [Songloft 音乐助手](docs/usage.md#songloft-音乐助手)后，电脑和已配对手机都能在[音乐页](docs/admin.md#音乐)搜索本地歌曲、点歌和随机播放。
**点击歌曲右侧的播放键会立即替换音箱队列。** 其他播放控制需在弹窗中确认。

[后台与手机配对指南](docs/admin.md) 介绍日志接入、常驻服务、修改设置和撤销授权。

### 6. 可选的语音识别服务

已有转写服务或只发送文字请求时可跳过。首次使用请按 [ASR 部署指南](asr/README.md) 安装独立依赖，
将 `asr/config.example.yaml` 复制为 `asr/config.yaml`，再启动 ASR。默认监听 `127.0.0.1:8769`，
使用本地模型，关闭在线回退。让音箱接入时需单独设置内网地址和 ASR 令牌。

在控制台的[语音识别](docs/admin.md#语音识别)页可选引擎、比较同一段录音的识别效果。
**在线主引擎会上传每段录音。** 选用本地引擎并配置在线备用时，识别异常也会上传。
另开慢请求回退后，本地识别 1.5 秒仍未完成就会把同一段录音发给 DeepSeek。

## 配置说明

| 文件 | 用途 |
|---|---|
| `config/devices.yaml` | 示例设备型号、别名、角色、绑定、开关、接口 |
| `config/permissions.yaml` | HA 路径、允许区域、禁用/只读实体、区域外词、操作上限 |
| `config/intents.yaml` | 本地中文短语、设备总览意图、同义句改写、传感器查询组合 |
| `config/dialogue.yaml` | 结束/取消语句、确认策略、模型、本机记忆、联网超时与缓存 |
| `prompts/system.md` | 大模型行为与工具使用策略 |
| `prompts/room_plan.md` | 设备计划工具的描述与限制 |
| `prompts/sensor_speech.md` | 传感器读数转自然口语的提示词 |
| `~/.config/home-voice-router/settings.json` | 本机运行时 Token、HA-MCP 路径、DeepSeek Key（永不入库） |

已有安装升级时先备份个人 YAML，合并代码后重新安装依赖并执行 `python main.py --check`。
旧版 `dialogue.yaml` 未填写的新字段会采用[默认值](config/dialogue.yaml)。
任务和偏好保存在 `~/.local/share/home-voice-router/` 下。详见[控制规则与维护](docs/usage.md)。

## 联网搜索与网页抓取

配置 DeepSeek API Key 并启用 `web_search` 后，Router 使用 DeepSeek Search 和 Fetch API。
`web_search` 最多返回 5 条结果，`web_fetch` 最多截取 4,000 字符。
普通联网问答最多进行三轮工具调用，同一轮对话中的重复请求复用结果。模型和联网调用可能产生费用。

`web_fast` 对常见新闻、软件版本问题先检索再总结。相同的成功回答默认在内存中缓存 90 秒，
说“重新查一下今天有什么科技新闻”可以刷新。关闭 `web_search` 会同时关闭快速搜索和网页抓取。
同一次会话可按序号[追问刚播过的新闻](docs/usage.md#追问刚播过的新闻)，前端需带回对话上下文。

## 数据与权限

- 家庭设备清单来自本地 HA 注册表与 HA-MCP 可见范围的交集。模型只能提出候选操作。
- 使用 DeepSeek 时，按请求类型可能发送本轮问题、部分历史、候选设备名称和能力、
  选定的传感器读数、原生工具结果、搜索词或待抓取的网址。
- [对话记录](docs/admin.md#对话记录)默认关闭。开启后主机保存近 7 天内最多 200 条文字记录和耗时，
  不保存录音。已配对手机也可查看和删除。播报状态需要前端主动回传。
- 记忆口令由本机处理。任务数据库、记忆数据库、证书私钥、个人配置与实际日志请留在部署主机。
- 只在可信家庭内网使用。请勿把语音和管理端口转发到公网。详见 [SECURITY.md](SECURITY.md)。

## 测试

```bash
python -B -m unittest discover -q
```

测试使用模拟 HA-MCP、模型和搜索服务，以及临时 SQLite 文件和 TLS 证书。
无需真实设备和密钥。完整测试需要系统的 `openssl` 命令。
要单独验证语音识别，请先安装 `asr/requirements.txt` 中的依赖，
再从仓库根目录运行 `python -B -m unittest discover -s asr -q`，无需下载模型。

## 部署提示

systemd 示例，请按实际路径填写，并让服务以专用普通用户运行。

```ini
[Unit]
Description=Home Voice Router
After=network-online.target

[Service]
User=voice-router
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
项目，遵循其自身许可证。本仓库不包含固件、补丁镜像或厂商二进制。

## English overview

Home Voice Router connects XiaoAI OH2P and other non-streaming Chat Completions
clients to Home Assistant via HA-MCP. It supports scheduled actions, follow-up
commands, local preferences, state verification and optional DeepSeek search.
The optional web console runs on localhost. LAN access requires explicit opt-in
and HTTPS pairing. The repository contains demo configuration and offline tests.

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
