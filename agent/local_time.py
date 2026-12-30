"""只回答整句明确询问当前北京时间、日期或星期的口令。"""
import re

from agent.scheduler import local_now


_LEAD = re.compile(
    r"^(?:小爱同学)?(?:请问(?:一下)?|请你?|麻烦你?|你?(?:能不能|能否|可以|能))?(?:帮我|给我|替我)?"
    r"(?:告诉我|我想知道|你知道|看看|查查|查询|查看|(?:查|看|说|报|播报|读)一?下(?!时$)|播报|报告)?"
)
_END = re.compile(r"(?:吗|吧|呗|嘛|可以吗|好吗)?(?:谢谢你?)?$")
_ITEM = re.compile(
    r"(?:现在|当前|这会儿?|今天|今日|今儿个?)?[是的]?(?:"
    r"(?P<clock>(?:北京(?:时间)?(?:现在)?是?|时间是?)?几[点时](?:钟|几分(?:几秒)?)?|"
    r"什么时间|(?:北京)?时间(?:是?多少)?|报(?:个|一?下)?时间?)|"
    r"(?P<date>(?:日期是?)?(?:(?:几几?年|哪年|多少年)?几月)?几[号日]|(?:什么)?日期(?:是?多少)?)|"
    r"(?P<weekday>(?:星期|礼拜|周)几|星期))了?[呢呀啊啦]?"
)


def answer(literal: str) -> str | None:
    # 仅去掉标点、称呼和礼貌用语，不使用家居别名或意图改写后的文本。
    text = _END.sub("", _LEAD.sub("", literal))
    items = {}
    while text:
        match = _ITEM.match(text)
        if not match or match.lastgroup in items:
            return None
        items[match.lastgroup] = match[0]
        text = text[match.end():]
        if text.startswith(("和", "及", "、")) and len(text) > 1:
            text = text[1:]
    if not items:
        return None

    # 和定时队列使用同一时区。组合问题只读一次时钟，避免跨午夜时日期不一致。
    now = local_now()
    parts = []
    if "date" in items:
        year = f"{now.year}年" if "年" in items["date"] else ""
        parts.append(f"今天是{year}{now.month}月{now.day}日")
    if "weekday" in items:
        parts.append(("" if parts else "今天是") + "星期" + "一二三四五六日"[now.weekday()])
    if "clock" in items:
        clock = f"现在是{now.hour}点"
        if "秒" in items["clock"]:
            clock += f"{now.minute}分{now.second}秒"
        elif now.minute:
            clock += ("零" if now.minute < 10 else "") + f"{now.minute}分"
        else:
            clock += "整"
        parts.append(clock)
    return "，".join(parts) + "。"
