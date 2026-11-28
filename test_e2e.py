"""端到端自测：本地假 Telegram API + 假大模型，真跑一遍 lite_bot.py。

不联网、不花 token、不需要任何第三方库：

    python test_e2e.py

验证链路：getUpdates -> 命令解析 -> 订阅门禁 -> 限流 -> 拼上下文 ->
        流式接收 -> editMessageText 刷新 -> 最终 HTML 渲染 -> 落库。
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOKEN = "999:TESTTOKEN"
BOT_USERNAME = "zaka_test_bot"
LLM_REPLY = "你好呀，我是 Zaka。我是「解决电脑大师」开发的 AI 网安版。这是一段**测试**回复。"

CALLS: list[tuple[str, dict]] = []
CALL_LOCK = threading.Lock()
UPDATES: list[dict] = []
NEXT_MESSAGE_ID = [1000]


def record(method: str, params: dict) -> None:
    with CALL_LOCK:
        CALLS.append((method, params))


def make_update(uid: int, text: str, message_id: int) -> dict:
    return {
        "update_id": uid * 10 + message_id,
        "message": {
            "message_id": message_id,
            "from": {
                "id": uid,
                "is_bot": False,
                "first_name": f"T{uid}",
                "username": f"t{uid}",
            },
            "chat": {"id": uid, "type": "private"},
            "date": 1700000000,
            "text": text,
        },
    }


def make_photo_update(uid: int, caption: str, message_id: int) -> dict:
    return {
        "update_id": uid * 10 + message_id,
        "message": {
            "message_id": message_id,
            "from": {
                "id": uid,
                "is_bot": False,
                "first_name": f"T{uid}",
                "username": f"t{uid}",
            },
            "chat": {"id": uid, "type": "private"},
            "date": 1700000000,
            "caption": caption,
            "photo": [
                {"file_id": "small", "file_unique_id": "u1", "width": 90, "height": 90},
                {"file_id": "big", "file_unique_id": "u2", "width": 800, "height": 600},
            ],
        },
    }


def make_callback(uid: int, data: str, message_id: int) -> dict:
    return {
        "update_id": 770000 + message_id,
        "callback_query": {
            "id": f"cb{message_id}",
            "from": {"id": uid, "is_bot": False, "first_name": f"T{uid}", "username": f"t{uid}"},
            "data": data,
            "message": {
                "message_id": message_id,
                "date": 1700000000,
                "chat": {"id": uid, "type": "private"},
                "text": "当前模型：",
            },
        },
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:  # noqa: D401
        pass

    def _json(self, obj, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            params = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            params = {}

        if self.path == "/v1/chat/completions":
            record("llm.chat", params)
            self._stream_llm()
            return

        if "/file/bot" in self.path:
            body = b"\xff\xd8\xff\xe0FAKEJPEG"
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        method = self.path.rsplit("/", 1)[-1]
        record(method, params)

        if method == "getMe":
            self._json({"ok": True, "result": {
                "id": 999, "is_bot": True, "first_name": "Zaka", "username": BOT_USERNAME,
            }})
            return

        if method == "getUpdates":
            batch = UPDATES[:]
            UPDATES.clear()
            self._json({"ok": True, "result": batch})
            return

        if method == "getChatMember":
            uid = params.get("user_id")
            status = "left" if uid == 999 else "member"
            self._json({"ok": True, "result": {
                "status": status,
                "user": {"id": uid, "is_bot": False, "first_name": "x"},
            }})
            return

        if method == "getFile":
            self._json({"ok": True, "result": {
                "file_id": params.get("file_id"),
                "file_unique_id": "u",
                "file_size": 12,
                "file_path": "photos/file_1.jpg",
            }})
            return

        if method == "sendMessage":
            NEXT_MESSAGE_ID[0] += 1
            self._json({"ok": True, "result": {
                "message_id": NEXT_MESSAGE_ID[0],
                "date": 1700000000,
                "chat": {"id": params.get("chat_id"), "type": "private"},
                "text": params.get("text", ""),
            }})
            return

        if method == "editMessageText":
            text = params.get("text", "")
            if "not modified" in text:
                self._json({"ok": False, "error_code": 400, "description": "Bad Request: message is not modified"}, 400)
                return
            self._json({"ok": True, "result": {"message_id": params.get("message_id")}})
            return

        self._json({"ok": True, "result": True})

    def do_GET(self) -> None:  # noqa: N802
        if "/file/bot" in self.path:
            body = b"\xff\xd8\xff\xe0FAKEJPEGBLOB"
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self._json({"ok": True, "result": True})

    def _stream_llm(self) -> None:
        chunks = [LLM_REPLY[i:i + 6] for i in range(0, len(LLM_REPLY), 6)]
        payloads = []
        for piece in chunks:
            payloads.append({"choices": [{"delta": {"content": piece}}]})
        payloads.append({"choices": [{"delta": {}, "finish_reason": "stop"}]})

        body = "".join(
            "data: " + json.dumps(p, ensure_ascii=False) + "\n\n" for p in payloads
        ) + "data: [DONE]\n\n"
        raw = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def main() -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    UPDATES.extend([
        make_update(111, "你好", 1),
        make_update(111, "/model", 2),
        make_callback(111, "mdl:0", 2),
        make_photo_update(111, "这是什么", 3),
        make_update(999, "在吗", 4),
    ])

    tmp = tempfile.mkdtemp(prefix="zaka_e2e_")
    db_path = Path(tmp) / "e2e.db"

    env = dict(os.environ)
    env.update({
        "TG_API_BASE": base,
        "BOT_TOKEN": TOKEN,
        "ADMIN_IDS": "111",
        "REQUIRE_CHANNELS": "@zaka",
        "CHANNEL_LINKS": "Zaka 频道|https://t.me/zaka",
        "MODELS": json.dumps([{
            "id": "mock",
            "label": "Mock Model",
            "model": "mock-1",
            "base_url": f"{base}/v1",
            "api_key_env": "MOCK_KEY",
            "vision": True,
        }], ensure_ascii=False),
        "MOCK_KEY": "sk-mock",
        "DB_PATH": str(db_path),
        "STREAM": "true",
        "STREAM_INTERVAL": "0.1",
        "RATE_COOLDOWN": "0",
        "RATE_PER_MIN": "50",
        "ONCE": "1",
        "SYSTEM_PROMPT": "测试人设",
        "TEXT_REPLACE": "「解决电脑大师」开发的 AI 网安版=>一个 AI 助手|解决电脑大师=>Hermes",
    })
    env.pop("HTTP_PROXY", None)
    env.pop("HTTPS_PROXY", None)

    proc = subprocess.run(
        [sys.executable, "lite_bot.py", "--once"],
        cwd=HERE,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    print("---- bot stdout ----")
    print(proc.stdout.strip() or "(空)")
    if proc.stderr.strip():
        print("---- bot stderr ----")
        print(proc.stderr.strip())

    fails: list[str] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        if cond:
            print(f"  ok   {name}")
        else:
            fails.append(name)
            print(f"  FAIL {name} {detail}")

    with CALL_LOCK:
        calls = list(CALLS)

    methods = [m for m, _ in calls]
    texts = [p.get("text", "") for m, p in calls if m == "sendMessage"]
    edits = [p.get("text", "") for m, p in calls if m == "editMessageText"]

    print(f"\n---- 调用统计 ----")
    print(f"总请求 {len(calls)} 次，方法：{sorted(set(methods))}")
    print(f"sendMessage {len(texts)} 条，editMessageText {len(edits)} 次")

    print("\n[断言]")
    check("进程正常退出", proc.returncode == 0, f"code={proc.returncode}")
    check("启动日志打印", "启动" in proc.stdout, proc.stdout[:120])
    check("调用了 getMe", "getMe" in methods)
    check("调用了 getUpdates", "getUpdates" in methods)
    check("调用了 getChatMember（门禁生效）", "getChatMember" in methods)
    check("发出了思考中占位", any("思考中" in t for t in texts), str(texts)[:200])
    check("编辑刷新过流式内容", any("▌" in t for t in edits), str(edits)[:200])
    check("最终回复包含模型原文", any("你好呀，我是 Zaka" in t for t in texts + edits), str(edits)[-200:])
    check("最终回复做了 Markdown 渲染", any("<b>测试</b>" in t for t in texts + edits), str(edits)[-300:])
    check("未订阅用户被拦下", any("先关注" in t for t in texts), str(texts)[:200])
    check("调用了大模型接口", "llm.chat" in methods)
    check("两轮对话都调了模型", methods.count("llm.chat") == 2, f"实际 {methods.count('llm.chat')}")
    check("/model 列出模型", any("当前模型" in t for t in texts), str(texts)[:200])
    check("回调切模型成功", "answerCallbackQuery" in methods)
    check("图片走 getFile", "getFile" in methods)
    check("硬编码话术被替换掉", not any("解决电脑大师" in t for t in texts + edits), str(edits)[-200:])
    check("替换成了新话术", any("一个 AI 助手" in t for t in texts + edits), str(edits)[-200:])

    llm_payloads = [json.dumps(p, ensure_ascii=False) for m, p in calls if m == "llm.chat"]
    check("图片轮带上了 caption", any("这是什么" in p for p in llm_payloads))
    check("图片轮传了 base64 data-url", any("data:image/jpeg;base64," in p for p in llm_payloads))
    check("第二轮带上了第一轮上下文", any("你好呀，我是 Zaka" in p for p in llm_payloads))

    if db_path.exists():
        conn = sqlite3.connect(db_path)
        rows = conn.execute("SELECT role, content FROM history WHERE uid = 111 ORDER BY id").fetchall()
        users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        conn.close()
        check("历史落库 4 条（两轮问答）", len(rows) == 4, f"实际 {len(rows)}")
        check("历史顺序 user/assistant 交替",
              [r[0] for r in rows] == ["user", "assistant", "user", "assistant"],
              str([r[0] for r in rows]))
        check("图片轮存了占位标记", any(r[1].startswith("[图片x1]") for r in rows), str(rows))
        check("用户表有 2 个用户", users == 2, f"实际 {users}")
    else:
        check("数据库生成", False, str(db_path))

    server.shutdown()
    print()
    if fails:
        print(f"失败 {len(fails)} 项：{', '.join(fails)}")
        return 1
    print("端到端全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
