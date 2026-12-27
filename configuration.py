"""Read only local, non-secret configuration at process startup."""
import os
import re
from pathlib import Path
from zoneinfo import ZoneInfo
import yaml

ROOT = Path(__file__).resolve().parent
DATA_DIR = Path.home() / ".local/share/home-voice-router"
ZONE = ZoneInfo("Asia/Shanghai")
# Allow upgrades with an existing dialogue.yaml, without modifying it on startup.
DIALOGUE_DEFAULTS = dict(confirm_writes=True, local_memory=True, web_fast=True,
                         web_cache_seconds=90, web_timeout_seconds=12)


class Invalid(ValueError):
    """Safe message to return to the speaker."""


class UniqueLoader(yaml.SafeLoader):

    def construct_mapping(self, node, deep=False):
        pairs = self.construct_pairs(node, deep=deep)
        if len(dict(pairs)) != len(pairs):
            raise ValueError(f"第 {node.start_mark.line + 1} 行附近出现重复键")
        return dict(pairs)


def check(ok, message):
    if not ok:
        raise ValueError(message)


def string(x):
    return isinstance(x, str) and bool(x.strip())


def strings(values):
    return type(values) is list and all(map(string, values))


def words(phrases):
    """Treat user phrases as literals, preferring the longest match."""
    return "(?:" + "|".join(re.escape(s) for s in sorted(phrases, key=len, reverse=True)) + ")"


def read(name, expected, defaults=None):
    file = ROOT / "config" / (name + ".yaml")
    data = yaml.load(file.read_text(encoding="utf-8"), Loader=UniqueLoader)
    check(isinstance(data, dict), f"{file.name} 需要键值表")
    if defaults:
        data = {**defaults, **data}
    differences = set(data) ^ set(expected.split())
    check(not differences, f"{file.name} 检查多余或缺失字段 {differences}")
    return data


def validate(dev, perms, intents, dialogue):
    for mapping in [dev["models"], dev["roles"], dev["bindings"], dev["switches"], intents["rewrites"], intents["modes"]]:
        check(isinstance(mapping, dict) and all(string(k) and string(v) for k, v in mapping.items()), "请检查名称映射表")
    for mapping in [dev["aliases"], dev["ports"], perms["immediate"], intents["overview"]]:
        check(isinstance(mapping, dict) and all(string(k) and strings(v) for k, v in mapping.items()), "请检查短语列表，on 和 off 需加引号")
    check(isinstance(intents["sensor_queries"], dict), "sensor_queries 应为映射")
    for sentence, rule in intents["sensor_queries"].items():
        check(string(sentence) and type(rule) is dict and set(rule) == {"device", "fields"}
              and string(rule["device"]) and strings(rule["fields"]) and rule["fields"], "传感器查询需要设备名和字段列表")
    check(set(dev["bindings"]) == set(dev["roles"]) == {"lamp", "fan", "ac"}, "主实体绑定不完整")
    for key, domain in [("lamp", "light"), ("ac", "climate"), ("fan", "fan")]:
        check(re.fullmatch(domain + r"\.[a-z0-9_]+", dev["bindings"][key]), "主实体类型错误 " + key)
    seen = {}
    for name, aliases in dev["aliases"].items():
        for alias in [name, *aliases]:
            check(seen.setdefault(alias, name) == name, "设备别名冲突 " + alias)
    check(set(intents["modes"]) == {"cool", "heat", "dry", "fan_only"}, "空调模式配置不完整")
    check(set(intents["overview"]) == {"list", "control", "on", "off", "both"}, "总览类型有误")
    for cfg, keys in [(intents, "power_on power_off query_prefixes negative unsupported_lights"),
                     (perms, "outside_words excluded_categories"), (dialogue, "stop cancel")]:
        for key in keys.split():
            check(strings(cfg[key]) and cfg[key], key + " 需要非空短语列表")
    check(not set(intents["power_on"]) & set(intents["power_off"]), "开、关短语冲突")
    check(strings(perms["deny_entities"]) and strings(perms["read_only_devices"]), "请检查设备限制列表")
    check(all(string(perms[k]) for k in ("ha_config", "area_id", "area_name")), "区域或路径为空")
    check(Path(perms["ha_config"]).is_absolute(), "HA 配置目录需要绝对路径")
    check(all(string(dialogue[k]) for k in ("confirm", "model", "goodbye", "cancelled")), "请检查对话参数")
    check(type(dialogue["confirm_writes"]) is bool, "confirm_writes 应为 true 或 false")
    check(type(dialogue["web_search"]) is bool, "web_search 应为 true 或 false")
    check(type(dialogue["local_memory"]) is bool, "local_memory 应为 true 或 false")
    check(type(dialogue["web_fast"]) is bool, "web_fast 应为 true 或 false")
    check(type(dialogue["web_cache_seconds"]) is int and 0 <= dialogue["web_cache_seconds"] <= 600,
          "web_cache_seconds 应为 0 到 600 的整数")
    check(type(dialogue["web_timeout_seconds"]) is int and 3 <= dialogue["web_timeout_seconds"] <= 20,
          "web_timeout_seconds 应为 3 到 20 的整数")
    check(dialogue["confirm"] not in dialogue["cancel"] + dialogue["stop"], "确认词和取消或结束词冲突")
    for obj, k, limit in [(dialogue, "confirmation_seconds", 300), (dialogue, "history_chars", 12000),
                        (dialogue, "max_tokens", 4096), (perms, "max_reads", 10), (perms, "max_writes", 4)]:
        check(type(obj[k]) == int and 1 <= obj[k] <= limit, f"{k} 应为 1 到 {limit} 的整数")


try:
    DEVICES = read("devices", "models aliases roles bindings switches ports")
    PERMISSIONS = read("permissions", "ha_config area_id area_name deny_entities read_only_devices excluded_categories outside_words max_reads max_writes immediate")
    if os.getenv("HA_CONFIG_PATH"):
        PERMISSIONS["ha_config"] = os.environ["HA_CONFIG_PATH"]
    INTENTS = read("intents", "power_on power_off modes query_prefixes overview rewrites negative unsupported_lights sensor_queries")
    DIALOGUE = read("dialogue", "stop cancel confirm confirmation_seconds history_chars goodbye cancelled "
                    "model max_tokens web_search " + " ".join(DIALOGUE_DEFAULTS), DIALOGUE_DEFAULTS)
    validate(DEVICES, PERMISSIONS, INTENTS, DIALOGUE)
    IDS = DEVICES["bindings"]
    MODES = INTENTS["modes"]
    SYSTEM = (ROOT / "prompts/system.md").read_text(encoding="utf-8").strip()
    PLAN_PROMPT = (ROOT / "prompts/room_plan.md").read_text(encoding="utf-8").strip()
    SENSOR_PROMPT = (ROOT / "prompts/sensor_speech.md").read_text(encoding="utf-8").strip()
    PLAN_PROMPT = (PLAN_PROMPT.replace("{max_reads}", str(PERMISSIONS["max_reads"]))
                   .replace("{max_writes}", str(PERMISSIONS["max_writes"])))
    check(SYSTEM and PLAN_PROMPT and SENSOR_PROMPT, "提示词不能为空")
except (OSError, TypeError, ValueError, KeyError, yaml.YAMLError) as error:
    raise SystemExit(f"Router 配置检查失败，{error}") from None
