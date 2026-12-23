"""Private, per-user configuration. No secrets inside the project folder."""
from pathlib import Path
from getpass import getpass
import json
import os
import secrets
import re
import tempfile

STORE = Path.home() / ".config" / "home-voice-router" / "settings.json"
HA = Path(os.getenv("HA_CONFIG_PATH", "/config")) / ".storage/core.config_entries"


def load_settings():
    if STORE.stat().st_mode & 0o077:
        raise SystemExit("配置文件权限过宽，请将 settings.json 权限设为 600。")
    cfg = json.loads(STORE.read_text())
    if not re.fullmatch(r"/private_[a-zA-Z0-9_-]+", cfg["path"]) or len(cfg["token"]) < 32:
        raise SystemExit("请重新运行 python settings.py。")
    return cfg


def setup():
    old = load_settings() if STORE.exists() else {}
    try:
        entries = json.loads(HA.read_text())["data"]["entries"]
        paths = [e["data"].get("secret_path") for e in entries
                 if e["domain"] == "ha_mcp_tools" and not e.get("disabled_by") and e["data"].get("secret_path")]
        path = paths[0] if len(paths) == 1 else ""
    except (OSError, ValueError, KeyError):
        path = ""
    if not path:
        path = getpass("粘贴本机 HA-MCP 的 /private_... 路径或完整直连 URL（隐藏输入） ").strip()
        path = path[path.find("/private_"):] if "/private_" in path else ""
    if not re.fullmatch(r"/private_[a-zA-Z0-9_-]+", path):
        raise SystemExit("没有找到唯一的 HA-MCP 私有路径，配置未保存。")
    key = getpass("DeepSeek API Key（输入隐藏，回车沿用已有值，首次可留空，仅用本地规则） ").strip()
    key = key or old.get("deepseek_key", "")
    cfg = dict(path=path, token=old.get("token") or secrets.token_urlsafe(32), deepseek_key=key)
    STORE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=STORE.parent, delete=False) as file:
        json.dump(cfg, file)
    os.replace(file.name, STORE)
    print("已保存本机配置。DeepSeek", "已配置" if key else "未启用")

if __name__ == "__main__":
    setup()
