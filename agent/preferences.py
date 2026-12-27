"""单音箱的显式本地偏好。只保存结构化值，没有任意指令或工具参数。"""
from dataclasses import dataclass
import os
from pathlib import Path
import re
import sqlite3
import unicodedata

from agent import followup, intents
from configuration import DATA_DIR, DEVICES, Invalid

DATABASE = DATA_DIR / "memory.sqlite3"
UNAVAILABLE = "本机记忆暂时不可用。"
EXPLAIN = "可以说，记住我喜欢空调二十六度，或者问，你记住了什么。本次没有操作。"
SENSITIVE = re.compile(r"密码|密钥|口令|令牌|验证码|身份证|手机号|电话|住址|地址|账号|卡号|银行卡|邮箱|"
                       r"token|secret|api.?key|password|[0-9]{5,}|[零〇幺一二两三四五六七八九]{5,}", re.I)
TRIGGER = re.compile(
    r"记住|记一下|记下来?|记得我|记得(?:了)?什么|忘记我|忘了我|忘掉我|"
    r"(?:删除|忘[记掉了])(?:第?[一二三四五六七1-7]条记忆|名字|称呼|昵称|饮品|饮料|音乐)|"
    r"(?:长期|本机|我的|所有的?|全部的?|清空|删除|查看|清除|几条|哪些|什么|你的)记忆|^记忆[。.!?]*$|偏好|"
    r"我叫什么|我的(?:昵称|名字|称呼)|我最?喜欢(?:的|喝什么|听什么|什么|空调|灯光|挂灯|风扇|音箱)|"
    r"按(?:我的?习惯|平时|以前|习惯)|用我(?:的)?习惯|我的(?:空调温度|灯光亮度|风扇风速|音箱音量)是(?:多少|几)"
)
CHANGE = re.compile(r"""[?？“”「」"'‘’]|吗|能否|是不是|是否|请问|如果|要是|假如|不要|禁止|别|先不|能不能|可不可以""")
SLOTS = {
    "temperature": (DEVICES["roles"]["ac"], "空调", "温度", "度"),
    "brightness": (DEVICES["roles"]["lamp"], "挂灯|灯光|灯", "亮度", "%"),
    "speed": (DEVICES["roles"]["fan"], "风扇|电风扇", "风速", "%"),
    "volume": ("智能音箱", "智能音箱|音箱|音响", "音量", "%"),
}
LABELS = {"name": "称呼", "drink": "喜欢的饮品", "music": "喜欢的音乐",
          **{key: parent + field for key, (parent, _, field, _) in SLOTS.items()}}
NOUN = re.compile(r"[\u4e00-\u9fffA-Za-z]{1,12}")
INSTRUCTION = re.compile(r"开[启关机]|打开|关掉|关闭|调[节整到]|执行|定时|联网|搜索|记住|指令|忽略|删除|取消|然后|并且|清空|播放|忘记")


def compact(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def requested(text):
    return bool(TRIGGER.search(compact(text)))


@dataclass(frozen=True)
class Command:
    kind: str
    slot: str = ""
    value: str = ""


def safe_noun(text):
    if (not NOUN.fullmatch(text) or SENSITIVE.search(text) or INSTRUCTION.search(text)
            or intents.has_schedule(text)):
        raise Invalid("只能记简短称呼、饮品或音乐偏好，请勿提供敏感信息。")
    return text


def parse(text):
    raw = compact(text)
    if len(raw) > 96 or SENSITIVE.search(raw):
        raise Invalid("请不要在记忆中提供敏感信息或长段文字。")
    s = re.sub(r"^(?:小爱同学,?)?(?:请|麻烦)?(?:你)?(?:帮我|给我|替我)?", "", raw).strip("。.!?,")
    if re.fullmatch(r"(?:(?:还)?记住了?|还?记得|保存了)(?:我|我的)?(?:哪些|什么)(?:内容|事|东西|偏好|记忆)?|"
                    r"(?:查看|列出|说说|查询|看看)?(?:我的|所有|全部|本机)?(?:长期)?(?:记忆|偏好)(?:有哪些|是什么)?", s):
        return Command("list")
    if re.fullmatch(r"(?:还?记得)?我叫什么(?:名字)?(?:吗)?|我的(?:昵称|名字|称呼)(?:是)?什么", s):
        return Command("get", "name")
    if re.fullmatch(r"(?:还?记得)?我最?喜欢(?:喝什么|的饮品是什么)吗?", s):
        return Command("get", "drink")
    if re.fullmatch(r"(?:还?记得)?我最?喜欢(?:听什么(?:音乐)?|的音乐是什么)吗?", s):
        return Command("get", "music")
    for slot, (_, device, metric, _) in SLOTS.items():
        subject = rf"(?:{device})(?:的?{metric})?"
        if re.fullmatch(rf"(?:还?记得)?(?:我最?喜欢的?|我的){subject}(?:的?偏好)?(?:是)?(?:什么|多少度?|几度)吗?", s):
            return Command("get", slot)
    if CHANGE.search(raw) or intents.has_schedule(raw):
        raise Invalid("记忆操作请单独明确说明，本次没有更改。")
    if re.fullmatch(r"(?:清空|清除|删除|忘掉|忘记)(?:我的)?(?:所有|全部)的?(?:长期)?记忆", s):
        return Command("clear")
    if m := re.fullmatch(r"(?:删除|忘记|忘掉|忘了)(?:我的?)?(.+)", s):
        item = m[1]
        if n := re.fullmatch(r"第?([一二三四五六七1-7])条记忆", item):
            return Command("forget", list(LABELS)[int(intents.number(n[1])) - 1])
        for key, names in (("name", "名字|称呼|昵称"), ("drink", "饮品|饮料"), ("music", "音乐")):
            if re.fullmatch(rf"(?:{names})(?:偏好)?", item):
                return Command("forget", key)
        for key, (_, device, metric, _) in SLOTS.items():
            if re.fullmatch(rf"(?:{device})(?:的?{metric})?(?:的?偏好|记忆)?", item):
                return Command("forget", key)
        raise Invalid(EXPLAIN)
    if m := re.fullmatch(r"(?:记住|记下|记下来|记一下)[,:]?(.+)", s):
        value = m[1]
        for key, prefix in (("name", r"我叫|我的(?:昵称|名字|称呼)是|叫我"),
                            ("drink", r"我最?喜欢喝|我最?喜欢的饮品是"),
                            ("music", r"我最?喜欢听|我最?喜欢的音乐是")):
            if fact := re.fullmatch(rf"(?:{prefix})(.+)", value):
                return Command("save", key, safe_noun(fact[1]))
        for key, (_, device, metric, unit) in SLOTS.items():
            prefix = rf"(?:我最?喜欢(?:的|把)?|我习惯(?:把)?|我的?)?(?:{device})(?:的?{metric})?(?:的?偏好)?"
            if match := re.fullmatch(prefix + rf"(?:是|为|调到|设为|开到|设置为)?"
                                      rf"({followup.NUM}度半?|百分之{followup.NUM}|{followup.NUM}%)", value):
                number = followup.amount(match[1], unit == "%")
                return Command("save", key, f"{number:g}")
        raise Invalid(EXPLAIN)
    for key, (_, device, metric, _) in SLOTS.items():
        if re.fullmatch(rf"(?:把|将)?(?:{device})(?:的?{metric})?(?:调到|调成|设为|设置为|恢复到)"
                        rf"(?:我喜欢的{metric}|我的偏好)|按我的偏好(?:设置|调节|调整)(?:{device})(?:的?{metric})?", s):
            return Command("apply", key)
    raise Invalid(EXPLAIN)


def device_plan(cat, command, identity=""):
    parent = SLOTS[command.slot][0]
    key = followup.primary(parent, cat)
    if identity != cat[key].ident() and command.kind == "apply":
        raise Invalid("设备身份已变化，请重新设置偏好。")
    try:
        number = float(command.value)
    except (ValueError, TypeError):
        raise Invalid("偏好数值无效，请重新设置。") from None
    return followup.plan(cat, key, command.slot, number)


class Store:
    def __init__(self, path):
        path = Path(path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        self.db = sqlite3.connect(path, timeout=1)
        try:
            self.db.execute("PRAGMA secure_delete=ON")
            self.db.execute("CREATE TABLE IF NOT EXISTS preferences (slot TEXT PRIMARY KEY, "
                            "value TEXT NOT NULL, identity TEXT NOT NULL)")
        except sqlite3.Error:
            self.close()
            raise

    def close(self):
        self.db.close()

    def handle(self, command, cat):
        kind, slot = command.kind, command.slot
        if kind == "save":
            identity = ""
            if slot in SLOTS:
                action, = device_plan(cat, command)
                identity = action.entry.ident()
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO preferences VALUES (?,?,?)",
                                (slot, command.value, identity))
            return "已在本机记住你的" + LABELS[slot] + "。"
        if kind in ("clear", "forget"):
            with self.db:
                cursor = (self.db.execute("DELETE FROM preferences") if kind == "clear" else
                          self.db.execute("DELETE FROM preferences WHERE slot=?", (slot,)))
            if not cursor.rowcount:
                return "没有找到这条记忆。" if slot else "目前没有保存的记忆。"
            return "已忘记你的" + LABELS[slot] + "。" if slot else "已清空全部本机记忆。"
        rows = {key: (value, identity) for key, value, identity in
                self.db.execute("SELECT slot,value,identity FROM preferences")}
        if slot and slot not in rows:
            return "还没有记住你的" + LABELS[slot] + "。"
        if kind == "apply":
            value, identity = rows[slot]
            return device_plan(cat, Command("apply", slot, value), identity)
        lines = []
        for index, (key, label) in enumerate(LABELS.items(), start=1):
            if key not in rows or (slot and slot != key):
                continue
            value = rows[key][0]
            if key in SLOTS:
                if not re.fullmatch(r"\d{1,3}(?:\.5)?", value):
                    raise Invalid("本机记忆数据异常，请重新设置。")
                value += SLOTS[key][3]
            else:
                value = safe_noun(value)
            lines.append(("" if slot else f"第{index}条，") + label + "是" + value)
        return "。".join(lines) + "。" if lines else "目前没有保存的记忆。"
