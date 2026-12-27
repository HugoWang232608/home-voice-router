"""常用口令解析。所有别名按最长词匹配，写操作必须整句匹配。"""
import re
import unicodedata
from dataclasses import dataclass
from configuration import DEVICES, INTENTS, MODES, Invalid, words
from policy.validator import checked
from tools.capabilities import describe_device

DEVICE_WORDS = DEVICES["aliases"]
ALIASES = {k: words([name, *DEVICE_WORDS.get(name, [])]) for k, name in DEVICES["roles"].items()}
ON = words(INTENTS["power_on"])
OFF = words(INTENTS["power_off"])
QUERY = words(INTENTS["query_prefixes"])
SCHEDULE_UNSUPPORTED = "没能确定定时任务，请在一句话里说清时间、设备和动作。这次没有操作设备。"
NUMERAL = r"[0-9零〇一二两三四五六七八九十百幺]"
MEASUREMENT = re.compile(rf"{NUMERAL}{{1,6}}点{NUMERAL}{{1,4}}(?=度|摄氏度|°|%|开尔文)")
SMALL_CHANGE = re.compile(r"(?<=[亮暗高低大小冷热暖凉快慢强弱轻重响静开关多少])(?:一|1)点(?!钟|半|整|一刻|三刻)")
SCHEDULE = re.compile(
    rf"(?:{NUMERAL}|几)[点时]|[早晚]{NUMERAL}|[0-9]{{1,2}}[:.][0-9]{{2}}(?![0-9度°%])|[0-9](?:am|pm)|"
    rf"(?:{NUMERAL}|半|几)个?(?:秒|分(?!贝|之)|小时|钟|刻钟|刻后|天后|周后|月后|年后|min)|"
    rf"{NUMERAL}[月日]|{NUMERAL}号(?!插座|口|开关|灯)|(?:周|星期|礼拜)[一二三四五六日天末1-7]|"
    r"定时|定一个时|定个时|预约|预定|倒计时|延时|延迟|提醒|计划任务|按时|到时|到点|准时|"
    r"稍后|稍晚|晚点|晚些|过会|一会|一阵子|等会|等下|待会|待到|过一段|之后|之前|以后|提前|"
    r"每天|每日|每晚|每早|每个?周|每隔|每逢|每次|工作日|周末|下周|下个?月|明天|明日|后天|"
    r"今晚|今早|今夜|明早|明晚|明儿|明晨|早晨|早上|上午|中午|下午|晚上|夜里|半夜|凌晨|"
    r"清晨|傍晚|午夜|夜间|白天|午后|入夜|日出|日落|天黑|天亮|睡前|睡后|"
    r"(?:等到?|直到).{0,16}(?:回家|到家|回来|回去|下班|上班|起床|出门|再开|再关)|"
    r"(?:回家|到家|回来|回去|下班|上班|起床|出门|睡觉|睡着)(?:了)?(?:的?时候|时|前|后|再|就)",
    re.I,
)


def has_schedule(text):
    """保留时分分隔符，排除「二十六点五度」「调亮一点」等即时参数。"""
    compact = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
    compact = MEASUREMENT.sub("", compact)
    compact = re.sub(r"(?<=[升降加减])(?:一|1)点(?=点?[儿吧啊呀。.!！?？]*$)", "", compact)
    return bool(SCHEDULE.search(SMALL_CHANGE.sub("", compact)))


@dataclass(frozen=True)
class Action:
    device: str
    op: str
    value: float | None = None


def normalize(s):
    s = unicodedata.normalize("NFKC", s)
    s = re.sub(r"\s+", "", s).strip("。.!！,，?？")
    s = re.sub(r"^小爱同学[,，]?", "", s)
    s = re.sub(r"^(?:麻烦|请)?(?:你)?(?:帮我|给我|替我)?(?:把|将)?", "", s)
    if s in INTENTS["sensor_queries"] or s in INTENTS["rewrites"]:
        return INTENTS["rewrites"].get(s, s)
    s = re.sub(r"^(?:我的)?(?:家里|家|房间)(?:里)?(?:的)?", "", s)
    s = re.sub(r"(?:一下|吧|谢谢)$", "", s)
    return INTENTS["rewrites"].get(s, s)


def canonical(s):
    # Single pass: aliases may themselves contain a canonical name.
    aliases = {alias: name for name, values in DEVICE_WORDS.items() for alias in [name, *values]}
    return re.sub(words(aliases), lambda match: aliases[match[0]], s)


def sensor_rule(s):
    key = re.sub("^" + QUERY, "", canonical(s))
    return INTENTS["sensor_queries"].get(INTENTS["rewrites"].get(key, key))


def number(s):
    digits = "零一二三四五六七八九"
    s = s.replace("两", "二").replace("点", ".").replace("度半", ".5")
    if s == "一百":
        return 100
    if "十" in s:
        m = re.fullmatch(r"([一二三四五六七八九]?)十([一二三四五六七八九]?)(\.[五零50])?", s)
        if not m:
            raise Invalid("数字没听清，请再说一次。")
        s = str(10*digits.index(m[1] or "一") + digits.index(m[2] or "零")) + (m[3] or "")
    s = s.translate(str.maketrans(digits, "0123456789"))
    if not re.fullmatch(r"\d{1,3}(?:\.\d+)?", s):
        raise Invalid("数字没听清，请再说一次。")
    return float(s)


def local(s):
    for dev, word in ALIASES.items():
        for op, verb in (("on", ON), ("off", OFF)):
            if re.fullmatch(rf"(?:{verb}(?:一下)?(?:家里的?)?{word}|{word}{verb})", s):
                return [Action(dev, op)]
        if re.fullmatch(rf"(?:现在|我想知道|{QUERY})?{word}(?:现在)?(?:什么状态|的?状态|[开关][了着](?:吗|没有?)|开没开|关没关|是否[开关]着)[呀啊呢]?", s):
            return [Action(dev, "status")]
    if re.fullmatch(r"(?:现在)?(?:空调(?:现在)?(?:设了|设置的|设定的|目标温度|温度)?(?:是)?(?:多少度|几度)|室温(?:是)?多少度?)", s):
        return [Action("ac", "status")]
    if re.fullmatch(ALIASES["lamp"] + r"亮度(?:是)?多少", s):
        return [Action("lamp", "status")]
    num = r"[0-9.点零一二两三四五六七八九十百]+"
    m = re.fullmatch(ALIASES["lamp"] + rf"(?:的)?(?:亮度)?(?:设置为|调成|调到|设置到|设为|调至|设到)?(?:百分之({num})|({num})%)", s)
    if m:
        return [Action("lamp", "brightness", number(m[1] or m[2]))]
    mode = "|".join(map(re.escape, MODES.values()))
    m = re.fullmatch(rf"({ON})?空调(?:的)?(?:温度|模式)?(?:设置为|设定为|调成|调到|转到|切换到|切换成|设置到|设为|调至|设到|改成|改为|开到)?(?:({mode})(?:模式)?[,]?)?(?:({num})(°C|°c|°|摄氏度|度半|度))?", s)
    if m and (m[2] or m[3]):
        out = []
        if m[2]:
            out.append(Action("ac", next(k for k, v in MODES.items() if v == m[2])))
        elif m[1] or "开到" in s:
            out.append(Action("ac", "on"))
        if m[3]:
            out.append(Action("ac", "temperature", number(m[3] + ("度半" if m[4] == "度半" else ""))))
        return out
    return []


def room_question(s):
    for kind, phrases in INTENTS["overview"].items():
        if s in phrases:
            return kind
    t = re.sub(r"[,，。？！?!\s]", "", s)
    if re.fullmatch(r"(?:我|我的)?(?:房间|屋|家|家里)(?:里|内)?(?:现在)?有", t):
        return "fragment"
    t = re.sub("^" + QUERY, "", t)
    t = re.sub(r"^(?:(?:小爱同学|那么|那|请|麻烦|你|能不能|能否|可以|能|帮我|帮忙|给我|告诉我|让我|来|(?:看|查|列|瞧|确认|检查|查询|查看|说|读|报|统计|数|盘点|了解|显示|告诉我)(?:一?下|一遍|一下子)|看一看|查一查|瞧一瞧|瞅瞅|看看|查看|查询|查查|帮忙看|我想知道|看见|看到|读一下|说一下|列出|一下|知道|显示|列举|检测到|识别到|发现|访问|管理|控制|我家里|我家|我的|我|房间里|房间内|房间|屋里|屋内|家里|这里|里面|的|现在|目前|当前|一共|总共|都|已经))+", "", t)
    t = re.sub(r"(?:吗|呢|吧|啊|呀|谢谢|了|呗|嘛)+$", "", t)
    t = re.sub(r"(?:智能家居设备|智能家电|智能设备|智能家居|电器|家电|机器|装备)", "设备", t)
    t = re.sub(r"(?:哪一些|那些|哪几台|哪几个|哪几种|多少个|多少台|几台|几个|多少|什么|啥)", "哪些", t)
    t = re.sub(r"(?:运行着|正在运行|在运行|运行中|正在工作|在工作|工作中|开启状态|打开状态|开机状态|开着的|开着|打开了|开了|开启了|打开|开启|开机|通电)", "开", t)
    t = re.sub(r"(?:没开|未开|关闭状态|关机状态|关闭了|关着的|关着|关了|关闭|关机)", "关", t)
    t = re.sub(r"(?:是|还|都|目前|现在|当前|处于|正在|的|着|已经|在|了)", "", t)
    if re.fullmatch(r"(?:有?哪些设备|设备有?哪些|设备列表|设备清单|所有设备|全部设备|列一下设备|设备一览)", t):
        return "list" if not re.search("控制|操作", s) else "control"
    if re.fullmatch(r"(?:有?哪些(?:设备)?[开关]|有?[开关](?:设备)?有?哪些|设备有?哪些[开关]|[开关]有?哪些设备|有?哪些[开关]设备)", t):
        return "on" if "开" in t else "off"
    if re.fullmatch(r"(?:所有|各个|各|全部|这些)?设备(?:开关)?状态(?:怎么样|如何)?|(?:所有|全部)?设备开关情况", t):
        return "both"
    return None


def devices_in(t, cat):
    names = {e.parent for e in cat.values()} | set(DEVICE_WORDS) | {"空调"}
    pairs = sorted(((w, p) for p in names for w in [p, *DEVICE_WORDS.get(p, [])] if w), key=lambda z: -len(z[0]))
    found = set()
    for w, p in pairs:
        if w in t:
            found.add(p)
            t = t.replace(w, "")
    return found


def device_in(text, cat):
    found = devices_in(text, cat)
    return next(iter(found)) if len(found) == 1 else None


def device_question(s, history, cat):
    t = re.sub(r"[,，。？！?!\s]", "", s)
    parent = device_in(t, cat)
    tail = history.split("\n助手：")[-1] if "\n助手：" in history else ""
    if not parent and tail.startswith("路由器可以查询") and re.fullmatch(
            r"(?:那|那么)?(?:现在|当前|实时|具体|分别|查一下|看看|看下|读一下|它们|的|数据|数值|情况|是多少|多少|怎么样|呢|吧|都查一下|都查查|网速|上传速度|下载速度|连接设备数)+", t):
        parent = "路由器"
    if not parent:
        return None
    if (parent == "路由器" and re.search(r"哪些设备|什么设备|哪几台设备|连接名单", t)):
        return "路由器可以查连接设备数，但没有提供接入设备名单。"
    if re.fullmatch(r"(?:你)?(?:能|可以|能够|能不能|是否能)(?:直接)?控制.+[吗么]?", t) and not re.search(r"打开|关闭|调成|设为|调到|开机|关机", t):
        return describe_device(parent, "control", cat)
    if re.search(r"哪些|哪几|什么|可以查到啥|能查啥|能做啥|能干啥|支持啥|能做什么|有什么|能不能查到哪些", t):
        if re.search(r"控制|操作|能做|能干|能调节|可以调节", t):
            return describe_device(parent, "control", cat)
        if re.search(r"状态|信息|指标|数据|参数|传感器|属性|项目|功能|能力|能看|能查|能读|可以看|可以查|支持|查看|看见|可见|看到|读取", t) and not re.search(r"什么状态|什么模式|什么温度|什么档位|什么时候|哪些设备|什么设备", t):
            return describe_device(parent, "read", cat)
    if parent != "路由器":
        return None
    if re.search(r"设备名单|设备列表|设备名称|谁连", t):
        return "路由器当前只提供连接设备数、下载速度和上传速度，查不到接入设备名单。"
    if re.search(r"重启|关机|断开|修改|设置|限速|密码|怎么(?!样)|为什么|解释|取消|不要|历史|昨天|流量|信号|延迟|网关|地址|端口|IP|固件|品牌|型号|频段|丢包|教程|支持吗", t, re.I):
        return None
    want = []
    if re.search("下载|下行", t):
        want.append("下载速度")
    if re.search("上传|上行", t):
        want.append("上传速度")
    if not want and re.search("网速|带宽|上下行|上下传|速度|速率", t):
        want = ["下载速度", "上传速度"]
    if re.search(r"几台|几个|多少台|多少个|多少设备|连接数|设备数|在线数|联网数|终端数|连接数量|连了多少|多少联网的?设备", t):
        want.append("连接设备数")
    if not want and (re.search("状态|情况|实时数据|读数|当前数据|实时值", t) or (tail.startswith("路由器可以查询") and not device_in(t, cat))):
        want = ["下载速度", "上传速度", "连接设备数"]
    if not want:
        return None
    actions = []
    for field in want:
        matches = [k for k, e in cat.items() if e.parent == parent and e.domain == "sensor" and e.name.endswith(field)]
        if len(matches) != 1:
            return "暂时无法唯一确定路由器的" + field + "。"
        actions.append({"device": matches[0], "op": "status"})
    return checked({"actions": actions}, cat)


def lookup(cat, parent, name, kind="sensor"):
    matches = [key for key, entry in cat.items() if entry.parent == parent
               and entry.name.endswith(name) and entry.domain == kind]
    if not matches:
        raise Invalid(f"找不到{parent}的{name}，请检查设备名和字段。")
    if len(matches) > 1:
        raise Invalid(f"{parent}的{name}匹配到多个实体，请使用更完整的名称。")
    return matches[0]


def sensor_plan(rule, cat):
    actions = [{"device": lookup(cat, rule["device"], field), "op": "status"} for field in rule["fields"]]
    return checked({"actions": actions}, cat)


def direct(s, cat):
    for kind in INTENTS["unsupported_lights"]:
        if kind in s and not any(kind in e.title for e in cat.values()):
            raise Invalid("此类灯未在家里开放。")
    s = canonical(s)
    a = local(s)
    if a:
        return checked({"actions": [vars(x) for x in a]}, cat)

    def status(*ids):
        return checked({"actions": [dict(device=k, op="status") for k in ids]}, cat)
    custom = sensor_rule(s)
    if custom:
        return sensor_plan(custom, cat)
    purifier = "空气净化器"
    m = re.fullmatch(rf"({ON}|{OFF})(?:一下)?空气净化器", s)
    if m:
        return checked({"actions": [dict(device=lookup(cat, purifier, DEVICES["switches"][purifier], "switch"), op="on" if m[1] in INTENTS["power_on"] else "off")]}, cat)
    if re.fullmatch(r"(?:空气)?净化器(?:现在)?(?:开了吗|状态|什么状态|开着吗|关了吗|关了没)", s):
        return status(lookup(cat, purifier, DEVICES["switches"][purifier], "switch"))
    # Full sentence matching avoids executing a query when the user asked to change a setting.
    t = re.sub(r"[,，\s]", "", s)
    t = re.sub(r"^(?:那|那么)?(?:请)?(?:帮我)?", "", t)
    t = re.sub(r"^(?:用|通过|从)(?:米家)?(?:空气)?净化器(?:来)?", "", t)
    t = re.sub("^" + QUERY, "", t)
    t = re.sub(r"^(?:现在)?(?:我|我的)?(?:房间|屋|家里|室内|家)(?:里|内)?的?", "", t)
    t = t.replace("现在的", "现在")
    m = re.fullmatch(r"(?:现在)?(空调|空气净化器|净化器)?(?:显示|测得|测到|检测到)?的?(?:现在|当前|室内)?(温湿度|温度和湿度|温度湿度|湿度和温度|温度及湿度|温度|湿度|室温|室外温度|室外环境温度|空气质量|环境|PM2\.?5|滤芯寿命|滤芯剩余寿命|滤芯剩余时间)(?:现在)?(?:是|有|还剩)?(?:多少度|多少|怎么样|如何|几度|高吗|是多少|情况)?", t, re.I)
    if m:
        metric = m[2]
        if m[1] == "空调" or metric.startswith("室外"):
            if metric.startswith("室外"):
                return status(lookup(cat, "空调", "室外环境温度"))
            if metric in ("室温", "温度"):
                return status("ac")
            if "湿度" in metric:
                hum = lookup(cat, "空调", "室内湿度推算值")
                return status(hum) if metric == "湿度" else status("ac", hum)
            return []
        def air(metric):
            return lookup(cat, purifier, metric)
        if metric.startswith("滤芯"):
            return status(air("滤芯剩余时间" if "时间" in metric else "滤芯剩余寿命"))
        if metric.upper().startswith("PM"):
            return status(air("PM2.5"))
        if metric == "空气质量":
            return status(air("空气质量状态"), air("PM2.5"))
        if metric in ("室温", "温度", "湿度"):
            return status(air("温度" if metric == "室温" else metric))
        keys = [air("温度"), air("湿度")]
        if metric == "环境":
            keys.extend([air("空气质量状态"), air("PM2.5")])
        return status(*keys)
    if re.fullmatch(r"(?:路由器|网络|WiFi)(?:现在|当前)?(?:有|连接了)?(?:几台|多少台|多少)(?:设备|设备在线)", t, re.I):
        return status(lookup(cat, "路由器", "连接设备数"))
    return []
