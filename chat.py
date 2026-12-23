"""Optional local text client. Actual commands act on the configured home."""
from settings import load_settings
import httpx
import time

if __name__ == "__main__":
    token = load_settings()["token"]
    print("这是实际控制入口，明确的设备指令会立即执行。输入 /quit 退出。")
    history = []
    last = 0
    with httpx.Client(timeout=26, trust_env=False, headers={"Authorization": "Bearer " + token}) as client:
        while True:
            try:
                text = input("你 > ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if text == "/quit":
                break
            if not text:
                continue
            if time.monotonic()-last > 60:
                history = []
            question = ("最近对话历史：\n" + "\n".join(history[-6:]) + "\n当前用户：" if history else "") + text
            try:
                r = client.post("http://127.0.0.1:8770/v1/chat/completions", json={
                    "model": "home-voice-router", "stream": False, "messages": [{"role": "user", "content": question}]})
                r.raise_for_status()
                reply = r.json()["choices"][0]["message"]["content"]
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                print("请检查路由服务是否就绪。若已发送设备命令，请先确认结果再决定是否重试。")
                continue
            print("助手 >", reply)
            last = time.monotonic()
            history.extend(["用户：" + text, "助手：" + reply])
