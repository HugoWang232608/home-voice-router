"""音箱随请求附带短期历史。本机只存一次性待确认计划。"""
import time
from dataclasses import dataclass
from configuration import DIALOGUE, Invalid


def split_prompt(messages):
    if not isinstance(messages, list) or not messages or messages[-1].get("role") != "user":
        raise Invalid("没有找到当前用户的问题。")
    s = messages[-1]["content"]
    if isinstance(s, list):
        s = "".join(v.get("text", "") for v in s if v.get("type") == "text")
    if not isinstance(s, str) or not s.strip():
        raise Invalid("没有听清，请再说一次。")
    if s.startswith("最近对话历史：\n"):
        hist, sep, now = s.rpartition("\n当前用户：")
        if not sep:
            raise Invalid("没听清本次指令，请再说一次。")
        return now.strip(), hist[-DIALOGUE["history_chars"]:]
    return s.strip(), ""


@dataclass(frozen=True)
class Pending:
    expires: float
    plan: list
    prompt: str
    needs_history: bool

    @classmethod
    def propose(cls, plan, speaker):
        seconds = DIALOGUE["confirmation_seconds"]
        confirm = DIALOGUE["confirm"]
        window = "三十" if seconds == 30 else str(seconds)
        labels = "，再".join(q.label() for q in plan)
        prompt = f"建议{labels}。如需执行，请在{window}秒内说{confirm}。"
        return cls(time.monotonic() + seconds, plan, prompt, speaker)

    def valid(self, history):
        return time.monotonic() < self.expires and (
            not self.needs_history or history.endswith("助手：" + self.prompt)
        )
