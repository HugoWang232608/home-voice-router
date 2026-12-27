"""只解析本次请求的短期对话，不在请求间隐式沿用设备。"""
import re
import time
from dataclasses import dataclass
from agent import preferences
from agent.schedule_time import When
from configuration import DIALOGUE, Invalid


def content(message):
    value = message.get("content")
    if isinstance(value, list):
        value = "".join(v["text"] for v in value if isinstance(v, dict)
                        and v.get("type") == "text" and isinstance(v.get("text"), str))
    return value.strip() if isinstance(value, str) else ""


def history_text(lines):
    # 不把截断的句子当作完整指令。保留最后一段连续对话。
    size = len("最近对话历史：")
    recent = []
    for line in reversed(lines):
        size += len(line) + 1
        if size > DIALOGUE["history_chars"] or not re.fullmatch(r"(?:用户|助手)：.+", line):
            break
        if line.startswith("用户：") and preferences.requested(line[3:]):
            break
        recent.append(line)
    # 丢弃缺少对应用户问题的助手消息，含记忆回复和被长度限制截断的半轮。
    while recent and recent[-1].startswith("助手："):
        recent.pop()
    return "最近对话历史：\n" + "\n".join(reversed(recent)) if recent else ""


def split_prompt(messages):
    if not isinstance(messages, list) or not messages or messages[-1].get("role") != "user":
        raise Invalid("没有找到当前用户的问题。")
    s = content(messages[-1]).replace("\r\n", "\n")
    if not s:
        raise Invalid("没有听清，请再说一次。")
    if s.startswith("最近对话历史：\n"):
        hist, sep, now = s.rpartition("\n当前用户：")
        if not sep or not now.strip():
            raise Invalid("没听清本次指令，请再说一次。")
        return now.strip(), history_text(hist.splitlines()[1:])
    lines = []
    for message in reversed(messages[:-1]):
        role = {"user": "用户", "assistant": "助手"}.get(message.get("role"))
        text = content(message)
        if not role or not text or message.get("tool_calls") or text.startswith("最近对话历史："):
            break
        lines.append(role + "：" + " ".join(text.splitlines()))
    return s, history_text(list(reversed(lines)))


@dataclass(frozen=True)
class Pending:
    expires: float
    plan: list
    prompt: str
    needs_history: bool
    when: When | None = None

    @classmethod
    def propose(cls, plan, speaker, when=None):
        seconds = DIALOGUE["confirmation_seconds"]
        confirm = DIALOGUE["confirm"]
        window = "三十" if seconds == 30 else str(seconds)
        labels = "，再".join(q.label() for q in plan)
        if when is not None:
            labels = f"设置定时任务，{when.label}{labels}"
        prompt = f"建议{labels}。如需执行，请在{window}秒内说{confirm}。"
        return cls(time.monotonic() + seconds, plan, prompt, speaker, when)

    def valid(self, messages):
        if time.monotonic() >= self.expires:
            return False
        if not self.needs_history:
            return True
        # Only compare the previous answer locally. Memory turns are deliberately
        # removed from the conversation history used for planning.
        last = content(messages[-1]).replace("\r\n", "\n")
        if last.startswith("最近对话历史：\n"):
            return last.rpartition("\n当前用户：")[0].endswith("\n助手：" + self.prompt)
        return (len(messages) >= 2 and messages[-2].get("role") == "assistant"
                and content(messages[-2]) == self.prompt)
