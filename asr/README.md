# 可选的语音识别服务

音箱提交整段 WAV，服务返回识别文字。它不调用 Home Assistant，也不执行家居操作。
示例配置只用本地模型，识别失败也不会上传录音。已有语音前端的用户可以跳过此组件。

## 在 Apple Silicon Mac 上启动

在仓库根目录激活 Python 3.12 虚拟环境。若要在控制台测试录音，请让控制台和 ASR 使用同一个环境。
首次运行以下命令，下载模型后服务从本地缓存离线加载。

```sh
cd asr
python -m pip install -r requirements-mlx.txt
hf download mlx-community/Qwen3-ASR-0.6B-8bit
cp -n config.example.yaml config.yaml
python server.py
```

另开终端运行 `curl -fsS http://127.0.0.1:8769/health`。本地模式就绪时 `local_ready` 为 `true`。
本地模型启动后及每次空闲 15 分钟时，会用 1 秒合成静音预热。用自己的文件测试识别可运行

```sh
curl -fsS http://127.0.0.1:8769/v1/audio/transcriptions -F 'file=@speech.wav'
```

请求须带 `Content-Length`，multipart 请求体最大 1 MiB。仅接受 16 kHz 单声道 PCM16 WAV，最长 25 秒。
响应的 `text` 是转写文字，`X-ASR-Provider` 表示实际采用的引擎。客户端不能通过请求指定上传到云端。
服务不保存录音。与 Router 共用本机的对话记录时，识别文字和回复按[后台设置](../docs/admin.md)保留，可暂停或清空。

## 接入音箱

默认只监听 `127.0.0.1:8769`。要接入同一可信局域网的音箱，请将 `XIAOAI_BIND` 设为本机局域网 IPv4，
并单独生成一个 32 至 512 个可见 ASCII 字符的随机 ASR 令牌。不要复用 Router 的令牌。
将令牌保存到 `~/.local/share/home-voice-router/asr.token`，权限设为 `600`。
环境变量 `XIAOAI_TOKEN` 可覆盖这个值，受管部署时应与文件一致。

配置令牌后，包括 `/health` 在内的请求都须携带 `Authorization: Bearer <ASR 令牌>`。
在音箱的录音文件模式中将 `base_url` 设为 `http://<服务所在主机的局域网地址>:8769/v1`，
`api_key` 填 ASR 令牌。不支持实时 WebSocket。HTTP 不加密，请勿映射到公网。

## 可选云端识别与故障回退

Linux 上只使用在线识别或运行模拟测试时，安装 `requirements.txt` 即可，无需 MLX。
首次使用请复制 `config.example.yaml` 为 `config.yaml`。修改文件内的 `asr` 配置后重启 ASR。
下表中所有在线调用都会把校验后重新封装的完整 WAV 上传给对应服务，可能计费。

| `provider` | `fallback` | 录音交给谁 |
| --- | --- | --- |
| `local` | `false` | 仅本机。这是示例默认值。 |
| `local` | `true` | 本机加载或识别失败后使用 `fallback_provider`，可选 `deepseek` 或 `cloud`。省略时沿用百炼。 |
| `deepseek` | `false` | DeepSeek。无需本机模型。 |
| `deepseek` | `true` | DeepSeek 出错时再用本机模型。 |
| `cloud` | `false` | 百炼。无需本机模型。 |

- DeepSeek 优先读取 `DEEPSEEK_API_KEY`，未设置时读取当前用户的 `~/.config/home-voice-router/settings.json` 中的 `deepseek_key`，文件权限须为 `600`。
- 百炼读取 `DASHSCOPE_API_KEY`，还需在 `asr.cloud.workspace_id` 中填写北京地域的业务空间 ID。请勿把密钥写入 YAML。
- 本地优先且选用 DeepSeek 备用时，可显式开启 `slow_fallback: true`。本地等待 1.5 秒仍未完成时，同一段音频也会发给 DeepSeek。只采用第一份成功的结果，空文本也算成功。关闭慢请求回退仍会在本地报错时上传。若本机模型未加载成功，启用的在线备用引擎会处理后续所有录音，直到修复并重启服务。

按日志中的 `req` 关联 `ASR_DETAIL` 和 `ASR_ENGINE`，可查看预热状态、排队时间和各引擎耗时。
`ASR_TIMING` 只记录一次请求的总耗时和采用的引擎。触发在线识别后即便采用本地结果也可能计费。

## 离线自测

在本目录运行以下命令。测试使用合成音频和模拟接口，不需要密钥、模型或真实音箱。

```sh
python -m pip install -r requirements.txt
python -B -m unittest discover -q
```
