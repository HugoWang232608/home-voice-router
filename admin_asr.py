"""语音识别引擎与回退设置。写入前备份，仅重启 ASR，绝不向浏览器返回凭据。"""
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from tempfile import NamedTemporaryFile
from threading import Lock
import time

import httpx
import yaml

from admin_metrics import CTL, LSOF
from configuration import DATA_DIR, ROOT, Invalid, UniqueLoader
from settings import STORE

FILE = ROOT / "asr/config.yaml"
TOKEN = DATA_DIR / "asr.token"
BACKUPS = DATA_DIR / "backups/admin"
LOCK = Lock()
CHANGED = "语音识别配置已变化，请刷新后再试。"
UNAVAILABLE = "未能核对本机 ASR 服务，请检查服务状态。"
MODES = (("local", None), ("local", "deepseek"), ("local", "cloud"),
         ("deepseek", None), ("deepseek", "local"), ("cloud", None))


def _read(path, private=False):
    try:
        if path.parent.is_symlink():
            raise OSError
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            meta = os.fstat(fd)
            mode = stat.S_IMODE(meta.st_mode) & 0o777
            if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_nlink != 1
                    or private and mode & 0o077):
                raise OSError
            data = f.read(131073)
            if len(data) > 131072:
                raise OSError
            return data, mode
    except OSError:
        raise Invalid("无法读取本机语音配置，请检查文件和权限。") from None


def _deepseek_ready():
    # 受管服务与当前终端的环境变量可能不同，以 Router 的私有配置为准。
    try:
        obj = json.loads(_read(STORE, private=True)[0].decode("utf-8"))
        key = obj.get("deepseek_key") if isinstance(obj, dict) else None
        return isinstance(key, str) and bool(re.fullmatch(r"[!-~]+", key.strip()))
    except (ValueError, RecursionError):
        return False


def _cloud_ready(cfg):
    cloud = cfg.get("cloud")
    if not isinstance(cloud, dict):
        return False
    workspace = cloud.get("workspace_id")
    return (bool(os.getenv("DASHSCOPE_API_KEY", "").strip())
            and isinstance(workspace, str) and bool(re.fullmatch(r"[A-Za-z0-9-]{1,63}", workspace.strip()))
            and isinstance(cloud.get("model"), str) and bool(cloud["model"].strip()))


def _validate(provider, fallback, fallback_provider, slow_fallback=False):
    if (type(fallback) is not bool or fallback != (fallback_provider is not None)
            or (provider, fallback_provider) not in MODES):
        raise Invalid("请选择有效的主引擎和故障回退方式。")
    if type(slow_fallback) is not bool or (slow_fallback and (provider, fallback_provider) != ("local", "deepseek")):
        raise Invalid("慢请求回退仅支持本地识别并使用 DeepSeek 备用。")


def _mode(cfg):
    primary, enabled = cfg.get("provider"), cfg.get("fallback", False)
    backup = None
    if enabled:
        backup = "local" if primary == "deepseek" else cfg.get("fallback_provider", "cloud")
    mode = dict(provider=primary, fallback=enabled, fallback_provider=backup,
                slow_fallback=cfg.get("slow_fallback", False))
    _validate(**mode)
    return mode


def _parse(data):
    try:
        obj = yaml.load(data.decode("utf-8"), Loader=UniqueLoader)
        if type(obj) is not dict or type(obj.get("asr")) is not dict:
            raise ValueError
        _mode(obj["asr"])
        return obj
    except (ValueError, TypeError, RecursionError, yaml.YAMLError):
        raise Invalid("语音配置校验失败，请检查 ASR 的 config.yaml。") from None


def _render(data, obj, provider, fallback, fallback_provider, slow_fallback=False):
    """只修改 asr 下的引擎和回退设置，保留模型配置、注释及换行风格。"""
    text = data.decode("utf-8")
    cfg = obj["asr"]
    target = dict(cfg, provider=provider, fallback=fallback)
    if slow_fallback or "slow_fallback" in cfg:
        target["slow_fallback"] = slow_fallback
    if provider == "local" and fallback:
        target["fallback_provider"] = fallback_provider
    else:
        target.pop("fallback_provider", None)
    keyline = re.search(r"^( +)provider[ \t]*:", text, re.M)
    if keyline is None:
        raise Invalid("配置格式不适合自动修改，请检查 ASR 的 provider 字段。")
    indent = keyline[1]
    nl = "\r\n" if "\r\n" in text else "\n"
    for key in ("provider", "fallback", "fallback_provider", "slow_fallback"):
        if key not in cfg and key not in target:
            continue
        value = str(target.get(key)).lower()
        if key not in cfg:
            text = text[:keyline.start()] + f"{indent}{key}: {value}{nl}" + text[keyline.start():]
            continue
        pattern = rf"^({indent}{key}[ \t]*:[ \t]+)[A-Za-z]+(?=[ \t]*(?:#.*)?\r?$)"
        if key in target:
            text, count = re.subn(pattern, lambda m: m[1] + value, text, flags=re.M)
        else:
            # 移除失效值，仍保留行末注释，重复切换不会累积空行。
            text, count = re.subn(pattern + r"[ \t]*(?:((?:#.*)\r?$)|\r?\n|$)",
                                  lambda m: indent + m[2] if m[2] else "", text, flags=re.M)
        if count != 1:
            raise Invalid("配置格式不适合自动修改，请检查 ASR 的 config.yaml。")
    changed = text.encode("utf-8")
    if _parse(changed) != {**obj, "asr": target}:
        raise Invalid("语音配置更新结果不符，已停止保存。")
    return changed


def _status():
    """只有受管进程监听在本机接口时，才允许向该地址发送 ASR 令牌。"""
    if not CTL:
        return None, None, None
    try:
        check = subprocess.run([str(CTL), "status", "asr"], capture_output=True, text=True, timeout=5)
        if check.returncode == 1:
            return False, None, None
        match = re.fullmatch(r"asr +([0-9.]{7,15}):8769  已监听，PID ([1-9][0-9]{0,8})", check.stdout.strip())
        if check.returncode or not match:
            return None, None, None
        host = ipaddress.IPv4Address(match[1])
        if not host.is_private or host.is_unspecified or host.is_link_local:
            return None, None, None
        # Match both the local listener and its managed PID before sending credentials.
        listener = subprocess.run([LSOF, "-nP", "-a", "-p", match[2], "-iTCP:8769",
                                   "-sTCP:LISTEN", "-Fpn"], capture_output=True, text=True, timeout=3, check=True)
        fields = listener.stdout.splitlines()
        if f"p{match[2]}" in fields and f"n{host}:8769" in fields:
            return True, f"http://{host}:8769", int(match[2])
    except (ValueError, OSError, subprocess.SubprocessError):
        pass
    return None, None, None


def _credentials(url):
    if not url:
        raise Invalid(UNAVAILABLE)
    raw = _read(TOKEN, private=True)[0].strip()
    if not re.fullmatch(rb"[!-~]{32,512}", raw):
        raise Invalid(UNAVAILABLE)
    return url, raw.decode("ascii")


def _health(url):
    try:
        url, token = _credentials(url)
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=3) as client:
            response = client.get(url + "/health", headers={"Authorization": "Bearer " + token})
            response.raise_for_status()
            data = response.json()
        if (type(data) is not dict or type(data.get("local_ready")) is not bool
                or type(data.get("fallback")) is not bool):
            return None
        mode = {k: data.get(k) for k in ("provider", "fallback", "fallback_provider")}
        mode["slow_fallback"] = data.get("slow_fallback", False)
        # 旧版未返回备用引擎或繁忙状态。不能根据 YAML 假定运行中的备用服务。
        unknown = data["fallback"] and "fallback_provider" not in data and data.get("provider") == "local"
        if data["fallback"] and "fallback_provider" not in data and data.get("provider") == "deepseek":
            mode["fallback_provider"] = "local"
        if unknown and mode["slow_fallback"] is not False:
            return None
        if not unknown:
            _validate(**mode)
        if type(data.get("busy", False)) is not bool:
            return None
        return dict(mode, local_ready=data["local_ready"], busy=data.get("busy", False))
    except (ValueError, httpx.HTTPError, RecursionError):
        return None


def _snapshot(data, cfg):
    online, url, _ = _status()
    return dict(_mode(cfg), can_restart=bool(CTL), revision=hashlib.sha256(data).hexdigest(),
                deepseek_ready=_deepseek_ready(), cloud_ready=_cloud_ready(cfg),
                online=online, running=_health(url) if online else None)


def snapshot():
    with LOCK:
        if not FILE.exists() and not FILE.is_symlink():
            return {"configured": False}
        data, _ = _read(FILE)
        return _snapshot(data, _parse(data)["asr"])


def _idle(url):
    running = _health(url)
    if not running:
        raise Invalid(UNAVAILABLE)
    if running["busy"]:
        raise Invalid("语音识别正在使用，请稍后再保存。")
    try:
        result = subprocess.run([LSOF, "-nP", "-iTCP:8769", "-sTCP:ESTABLISHED", "-Fp"],
                                timeout=4, text=True, capture_output=True)
        if result.returncode == 1 and not result.stderr and not result.stdout:
            return
        if result.returncode == 0 and result.stdout:
            raise Invalid("语音识别正在使用，请稍后再保存。")
    except (OSError, UnicodeError, subprocess.SubprocessError):
        pass
    raise Invalid("无法确认 ASR 是否空闲，暂未重启。")


def _backup(data):
    try:
        BACKUPS.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = BACKUPS.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise OSError
        with NamedTemporaryFile(dir=BACKUPS, prefix=time.strftime("asr-%Y%m%d-%H%M%S-"),
                                suffix=".yaml", delete=False) as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except OSError:
        raise Invalid("备份语音配置失败，未保存。") from None


def _replace(expected, updated, mode):
    tmp = None
    try:
        with NamedTemporaryFile(dir=FILE.parent, prefix=".asr-", delete=False) as f:
            tmp = Path(f.name)
            f.write(updated)
            f.flush()
            os.fchmod(f.fileno(), mode)
            os.fsync(f.fileno())
        if _read(FILE) != (expected, mode):
            raise Invalid(CHANGED)
        os.replace(tmp, FILE)
    except OSError:
        raise Invalid("写入语音配置失败，请检查文件和权限。") from None
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _restart(data, cfg, old_pid):
    try:
        subprocess.run([str(CTL), "restart", "asr"], timeout=65, check=True, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        raise Invalid("ASR 服务重启失败。") from None
    expected = _mode(cfg)
    # 控制工具可能在旧进程退出前返回。等新进程真正接管后再验收。
    deadline = time.monotonic() + 15
    while True:
        online, url, pid = _status()
        if online and pid != old_pid:
            running = _health(url)
            if running:
                if (any(running[k] != v for k, v in expected.items()) or
                        ("local" in (expected["provider"], expected["fallback_provider"]) and not running["local_ready"])):
                    raise Invalid("ASR 引擎未按配置启动。")
                if _read(FILE)[0] != data:
                    raise Invalid(CHANGED)
                return dict(expected, can_restart=True, revision=hashlib.sha256(data).hexdigest(), deepseek_ready=_deepseek_ready(),
                            cloud_ready=_cloud_ready(cfg), online=online, running=running)
        if time.monotonic() >= deadline:
            raise Invalid(UNAVAILABLE)
        time.sleep(0.4)


def apply(provider, fallback, fallback_provider, revision, consent, slow_fallback=False):
    # 旧版页面只有故障回退的授权，不能据此开启慢请求上传。
    requested = dict(provider=provider, fallback=fallback, fallback_provider=fallback_provider,
                     slow_fallback=slow_fallback)
    _validate(**requested)
    engines = (provider, fallback_provider)
    uploading = "deepseek" in engines or "cloud" in engines
    if type(consent) is not bool or (uploading and not consent):
        raise Invalid("使用在线识别或在线回退前，请确认允许上传录音。")
    with LOCK:
        original, mode = _read(FILE)
        if revision != hashlib.sha256(original).hexdigest():
            raise Invalid(CHANGED)
        obj = _parse(original)
        cfg = obj["asr"]
        if "deepseek" in engines and not _deepseek_ready():
            raise Invalid("请先在本机配置 DeepSeek 密钥。")
        if "cloud" in engines and not _cloud_ready(cfg):
            raise Invalid("请先在本机配置百炼工作空间和密钥。")
        if "local" in engines and not (isinstance(cfg.get("local"), dict)
                                      and isinstance(cfg["local"].get("model"), str) and cfg["local"]["model"].strip()):
            raise Invalid("未配置本地模型，无法启用本地识别。")
        if _mode(cfg) == requested:
            return _snapshot(original, cfg)
        updated = _render(original, obj, **requested)
        if not CTL:
            _backup(original)
            _replace(original, updated, mode)
            return _snapshot(updated, _parse(updated)["asr"])
        online, url, pid = _status()
        if not online:
            raise Invalid(UNAVAILABLE)
        _idle(url)
        _backup(original)
        _replace(original, updated, mode)
        try:
            return _restart(updated, _parse(updated)["asr"], pid)
        except Invalid:
            try:
                _replace(updated, original, mode)
            except Invalid:
                raise Invalid("ASR 重启失败，文件已变化或无法回滚，请核对备份。") from None
            try:
                _restart(original, cfg, None)
            except Invalid:
                raise Invalid("原配置已还原，但服务恢复未确认，请检查 ASR。") from None
            raise Invalid("新设置未生效，已恢复原配置并重启 ASR。") from None
