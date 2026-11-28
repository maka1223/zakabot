#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Zaka AI 同款 Telegram 机器人 —— 零依赖版。

只用 Python 3.9+ 标准库，不需要 pip install 任何东西：

    python lite_bot.py

功能：无限对话 / 上下文记忆 / 频道订阅门禁 / 多模型切换 / 流式输出 /
     图片理解 / 限流 / 群组触发 / 管理统计。
配置全部读同目录 .env（见 .env.example）。

调试用环境变量：
    TG_API_BASE   默认 https://api.telegram.org，指向假服务器可离线自测
    ONCE=1        跑完一批更新就退出（自动化测试用）
"""
from __future__ import annotations

import base64
import json
import os
import re
import sqlite3
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path

from utils import approx_tokens, md_to_html, split_markdown, strip_markdown

BASE_DIR = Path(__file__).resolve().parent
TG_API = os.environ.get("TG_API_BASE", "https://api.telegram.org").rstrip("/")


# --------------------------------------------------------------------------
# .env 加载
# --------------------------------------------------------------------------
def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


load_dotenv(BASE_DIR / ".env")


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name) or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name) or default)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on", "y"}


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------
class ConfigError(RuntimeError):
    pass


def _load_models() -> list[dict]:
    specs: list[dict] = []
    raw = _env("MODELS")
    if raw:
        try:
            items = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"MODELS 不是合法 JSON：{exc}") from exc
        for idx, item in enumerate(items):
            if not isinstance(item, dict) or not item.get("model"):
                raise ConfigError(f"MODELS[{idx}] 缺少 model 字段")
            key_env = str(item.get("api_key_env") or "").strip()
            api_key = _env(key_env) if key_env else str(item.get("api_key") or "").strip()
            if not api_key:
                continue
            specs.append(
                {
                    "id": str(item.get("id") or f"m{idx}"),
                    "label": str(item.get("label") or item["model"]),
                    "model": str(item["model"]),
                    "base_url": str(item.get("base_url") or "https://api.openai.com/v1").rstrip("/"),
                    "api_key": api_key,
                    "vision": bool(item.get("vision", False)),
                }
            )
    if not specs:
        model = _env("LLM_MODEL")
        api_key = _env("LLM_API_KEY")
        if model and api_key:
            specs.append(
                {
                    "id": "default",
                    "label": model,
                    "model": model,
                    "base_url": _env("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/"),
                    "api_key": api_key,
                    "vision": _env_bool("LLM_VISION", False),
                }
            )
    if not specs:
        raise ConfigError("没有可用模型：请在 .env 里填 MODELS 或 LLM_MODEL + LLM_API_KEY")
    return specs


def build_config() -> dict:
    token = _env("BOT_TOKEN")
    if ":" not in token:
        raise ConfigError("BOT_TOKEN 未填或格式不对（去 @BotFather 拿，形如 123456:AA...）")

    admins = set()
    for chunk in re.split(r"[,\s]+", _env("ADMIN_IDS")):
        if chunk.lstrip("-").isdigit():
            admins.add(int(chunk))

    links = []
    for part in _env("CHANNEL_LINKS").split(","):
        part = part.strip()
        if not part:
            continue
        if "|" in part:
            label, url = part.split("|", 1)
            links.append({"label": label.strip() or "打开频道", "url": url.strip()})
        else:
            links.append({"label": "打开频道", "url": part})
    if not links:
        links = [{"label": "打开频道", "url": "https://t.me/zaka"}]

    db_path = Path(_env("DB_PATH", "data/lite.db"))
    if not db_path.is_absolute():
        db_path = BASE_DIR / db_path
    db_path.parent.mkdir(parents=True, exist_ok=True)

    models = _load_models()

    # 上游硬编码话术替换：格式 原文=>替换，多条用 | 分隔
    text_replace: list[tuple[str, str]] = []
    for part in _env("TEXT_REPLACE").split("|"):
        part = part.strip()
        if "=>" in part:
            old, _, new = part.partition("=>")
            if old.strip():
                text_replace.append((old.strip(), new.strip()))

    return {
        "token": token,
        "admins": admins,
        "models": models,
        "require_channels": [c.strip() for c in _env("REQUIRE_CHANNELS").split(",") if c.strip()],
        "channel_links": links,
        "system_prompt": _env("SYSTEM_PROMPT", "你是一个叫 Zaka 的 AI 助手，中文回答，简洁直接。"),
        "context_messages": max(2, _env_int("CONTEXT_MESSAGES", 30)),
        "context_chars": max(500, _env_int("CONTEXT_CHARS", 12000)),
        "stream": _env_bool("STREAM", True),
        "stream_interval": max(0.6, _env_float("STREAM_INTERVAL", 1.2)),
        "rate_per_min": max(1, _env_int("RATE_PER_MIN", 15)),
        "rate_cooldown": max(0.0, _env_float("RATE_COOLDOWN", 1.5)),
        "group_mode": (_env("GROUP_MODE", "mention").lower() or "mention"),
        "text_replace": text_replace,
        "db_path": db_path,
    }


# --------------------------------------------------------------------------
# Telegram API（urllib，无第三方库）
# --------------------------------------------------------------------------
class TgError(RuntimeError):
    def __init__(self, message: str, code: int = 0) -> None:
        super().__init__(message)
        self.code = code


class Tg:
    def __init__(self, token: str) -> None:
        self.token = token
        self.username = ""

    def api(self, method: str, http_timeout: float = 45.0, **params):
        url = f"{TG_API}/bot{self.token}/{method}"
        data = json.dumps(params, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=http_timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            try:
                payload = json.loads(body)
            except json.JSONDecodeError:
                raise TgError(f"HTTP {exc.code}: {body[:200]}", exc.code) from exc
        except urllib.error.URLError as exc:
            raise TgError(f"网络错误：{exc.reason}") from exc
        if not payload.get("ok"):
            raise TgError(str(payload.get("description", "unknown error")), int(payload.get("error_code", 0)))
        return payload.get("result")

    def me(self) -> dict:
        result = self.api("getMe")
        self.username = result.get("username", "")
        return result

    def send(self, chat_id: int, text: str, **extra):
        return self.api("sendMessage", chat_id=chat_id, text=text, **extra)

    def edit(self, chat_id: int, message_id: int, text: str, **extra) -> bool:
        try:
            self.api("editMessageText", chat_id=chat_id, message_id=message_id, text=text, **extra)
            return True
        except TgError as exc:
            if "not modified" in str(exc):
                return True
            if exc.code == 429:
                time.sleep(2.0)
            return False

    def typing(self, chat_id: int) -> None:
        try:
            self.api("sendChatAction", chat_id=chat_id, action="typing")
        except TgError:
            pass

    def get_chat_member(self, channel: str, uid: int) -> dict:
        return self.api("getChatMember", chat_id=channel, user_id=uid)

    def download_file(self, file_id: str) -> bytes:
        info = self.api("getFile", file_id=file_id)
        path = (info or {}).get("file_path")
        if not path:
            raise TgError("getFile 没返回 file_path")
        url = f"{TG_API}/file/bot{self.token}/{path}"
        with urllib.request.urlopen(url, timeout=90) as resp:
            return resp.read()


# --------------------------------------------------------------------------
# 大模型（OpenAI 兼容，SSE 流式）
# --------------------------------------------------------------------------
class LLMError(RuntimeError):
    pass


def _http_json(spec: dict, payload: dict, timeout: float = 180.0):
    url = f"{spec['base_url']}/chat/completions"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {spec['api_key']}",
        },
    )
    return urllib.request.urlopen(req, timeout=timeout)


def llm_stream(spec: dict, messages: list[dict]):
    payload = {
        "model": spec["model"],
        "messages": messages,
        "stream": True,
        "temperature": 0.7,
    }
    try:
        resp = _http_json(spec, payload)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:300]
        if exc.code == 429:
            raise LLMError("上游限流了（429），换个模型或稍后再试") from exc
        raise LLMError(f"模型接口 {exc.code}：{body}") from exc
    except urllib.error.URLError as exc:
        raise LLMError(f"连不上模型接口：{exc.reason}") from exc

    try:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line or not line.startswith("data:"):
                continue
            chunk = line[5:].strip()
            if chunk == "[DONE]":
                break
            try:
                obj = json.loads(chunk)
            except json.JSONDecodeError:
                continue
            choices = obj.get("choices") or []
            if not choices:
                continue
            piece = (choices[0].get("delta") or {}).get("content")
            if piece:
                yield piece
    finally:
        resp.close()


def llm_once(spec: dict, messages: list[dict]) -> str:
    payload = {"model": spec["model"], "messages": messages, "temperature": 0.7}
    try:
        resp = _http_json(spec, payload)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:300]
        raise LLMError(f"模型接口 {exc.code}：{body}") from exc
    except urllib.error.URLError as exc:
        raise LLMError(f"连不上模型接口：{exc.reason}") from exc
    with resp:
        obj = json.loads(resp.read().decode("utf-8"))
    choices = obj.get("choices") or []
    if not choices:
        return ""
    return (choices[0].get("message") or {}).get("content") or ""


def build_messages(cfg: dict, history: list[dict], prompt: str, images: list[bytes]) -> list[dict]:
    messages: list[dict] = [{"role": "system", "content": cfg["system_prompt"]}]
    messages.extend({"role": h["role"], "content": h["content"]} for h in history)
    if images:
        parts: list[dict] = []
        if prompt.strip():
            parts.append({"type": "text", "text": prompt.strip()})
        for blob in images:
            b64 = base64.b64encode(blob).decode("ascii")
            parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
        messages.append({"role": "user", "content": parts})
    else:
        messages.append({"role": "user", "content": prompt.strip()})
    return messages


# --------------------------------------------------------------------------
# SQLite
# --------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    uid INTEGER PRIMARY KEY,
    username TEXT,
    first_name TEXT,
    model_id TEXT,
    msg_count INTEGER NOT NULL DEFAULT 0,
    tokens INTEGER NOT NULL DEFAULT 0,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uid INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    ts INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_history_uid ON history(uid, id DESC);
"""


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    def touch_user(self, uid: int, username: str | None, first_name: str | None) -> None:
        now = int(time.time())
        with self.lock:
            self.conn.execute(
                """
                INSERT INTO users (uid, username, first_name, first_seen, last_seen)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(uid) DO UPDATE SET
                    username = excluded.username,
                    first_name = excluded.first_name,
                    last_seen = excluded.last_seen
                """,
                (uid, username, first_name, now, now),
            )
            self.conn.commit()

    def get_model(self, uid: int) -> str | None:
        with self.lock:
            row = self.conn.execute("SELECT model_id FROM users WHERE uid = ?", (uid,)).fetchone()
        return row["model_id"] if row and row["model_id"] else None

    def set_model(self, uid: int, model_id: str) -> None:
        with self.lock:
            self.conn.execute("UPDATE users SET model_id = ? WHERE uid = ?", (model_id, uid))
            self.conn.commit()

    def add_message(self, uid: int, role: str, content: str) -> None:
        with self.lock:
            self.conn.execute(
                "INSERT INTO history (uid, role, content, ts) VALUES (?, ?, ?, ?)",
                (uid, role, content, int(time.time())),
            )
            self.conn.commit()

    def recent(self, uid: int, limit: int) -> list[dict]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT role, content FROM history WHERE uid = ? ORDER BY id DESC LIMIT ?",
                (uid, limit),
            ).fetchall()
        return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]

    def clear(self, uid: int) -> int:
        with self.lock:
            cur = self.conn.execute("DELETE FROM history WHERE uid = ?", (uid,))
            self.conn.commit()
            return cur.rowcount or 0

    def trim(self, uid: int, keep: int) -> None:
        with self.lock:
            self.conn.execute(
                """
                DELETE FROM history WHERE uid = ? AND id NOT IN (
                    SELECT id FROM history WHERE uid = ? ORDER BY id DESC LIMIT ?
                )
                """,
                (uid, uid, keep),
            )
            self.conn.commit()

    def bump_usage(self, uid: int, tokens: int) -> None:
        with self.lock:
            self.conn.execute(
                "UPDATE users SET msg_count = msg_count + 1, tokens = tokens + ?, last_seen = ? WHERE uid = ?",
                (tokens, int(time.time()), uid),
            )
            self.conn.commit()

    def stats(self) -> dict:
        with self.lock:
            u = self.conn.execute(
                "SELECT COUNT(*) c, COALESCE(SUM(tokens),0) t, "
                "COALESCE(SUM(CASE WHEN last_seen >= ? THEN 1 ELSE 0 END),0) d FROM users",
                (int(time.time()) - 86400,),
            ).fetchone()
            m = self.conn.execute("SELECT COUNT(*) c FROM history").fetchone()
        return {"users": u["c"], "tokens": u["t"], "today": u["d"], "messages": m["c"]}

    def all_uids(self) -> list[int]:
        with self.lock:
            return [r["uid"] for r in self.conn.execute("SELECT uid FROM users").fetchall()]


# --------------------------------------------------------------------------
# 门禁 + 限流
# --------------------------------------------------------------------------
class Gate:
    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.cache: dict[tuple[int, str], tuple[bool, float]] = {}
        self.warned = 0

    def check(self, tg: Tg, uid: int, use_cache: bool = True) -> list[str]:
        channels = self.cfg["require_channels"]
        if not channels:
            return []
        now = time.monotonic()
        missing = []
        for channel in channels:
            key = (uid, channel)
            hit = self.cache.get(key)
            if use_cache and hit and now - hit[1] < 300:
                if not hit[0]:
                    missing.append(channel)
                continue
            ok = True
            try:
                member = tg.get_chat_member(channel, uid)
                status = str(member.get("status", "")).lower()
                ok = status in {"creator", "administrator", "member"}
            except TgError:
                self.warned += 1
                if self.warned % 20 == 1:
                    print(f"[gate] 无法校验 {channel}，请把 bot 设为该频道管理员；本次放行", flush=True)
                ok = True
            self.cache[key] = (ok, now)
            if not ok:
                missing.append(channel)
        return missing

    def invalidate(self, uid: int) -> None:
        for key in [k for k in self.cache if k[0] == uid]:
            self.cache.pop(key, None)


class Limiter:
    def __init__(self, per_min: int, cooldown: float) -> None:
        self.per_min = per_min
        self.cooldown = cooldown
        self.hits: dict[int, list[float]] = {}
        self.last: dict[int, float] = {}
        self.lock = threading.Lock()

    def allow(self, uid: int) -> tuple[bool, str]:
        now = time.monotonic()
        with self.lock:
            if self.cooldown and now - self.last.get(uid, 0.0) < self.cooldown:
                wait = self.cooldown - (now - self.last.get(uid, 0.0))
                return False, f"太快了，等 {wait:.1f} 秒再发"
            bucket = [t for t in self.hits.get(uid, []) if now - t <= 60.0]
            if len(bucket) >= self.per_min:
                wait = 60.0 - (now - bucket[0])
                return False, f"每分钟最多 {self.per_min} 条，{wait:.0f} 秒后再试"
            bucket.append(now)
            self.hits[uid] = bucket
            self.last[uid] = now
            return True, ""


# --------------------------------------------------------------------------
# 机器人主体
# --------------------------------------------------------------------------
WELCOME = (
    "<b>Zaka AI</b>\n\n"
    "无限对话，直接问就行。支持上下文记忆、多模型切换、图片理解。\n\n"
    "<b>命令</b>\n"
    "/reset  清空这个对话的上下文\n"
    "/model  切换模型\n"
    "/help   使用说明\n\n"
    "发消息开始 👇"
)

HELP = (
    "<b>能干什么</b>\n"
    "· 直接发文字：聊天、写代码、翻译、总结都行\n"
    "· 发图片：看图、OCR、分析截图（需要视觉模型）\n"
    "· 上下文自动记住最近几轮，/reset 清空\n"
    "· 群里 @我 或者回复我的消息才会回答\n\n"
    "<b>命令</b>\n"
    "/start /reset /model /help"
)


class Bot:
    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.tg = Tg(cfg["token"])
        self.store = Store(cfg["db_path"])
        self.gate = Gate(cfg)
        self.limiter = Limiter(cfg["rate_per_min"], cfg["rate_cooldown"])
        self.user_locks: dict[int, threading.Lock] = {}
        self.lock_guard = threading.Lock()

    # ---------- 基础 ----------
    def user_lock(self, uid: int) -> threading.Lock:
        with self.lock_guard:
            lock = self.user_locks.get(uid)
            if lock is None:
                lock = threading.Lock()
                self.user_locks[uid] = lock
            return lock

    def apply_replace(self, text: str) -> str:
        """上游硬编码话术替换（TEXT_REPLACE）。"""
        for old, new in self.cfg.get("text_replace") or []:
            text = text.replace(old, new)
        return text

    def resolve_model(self, uid: int) -> dict:
        saved = self.store.get_model(uid)
        if saved:
            for spec in self.cfg["models"]:
                if spec["id"] == saved:
                    return spec
        return self.cfg["models"][0]

    def gate_keyboard(self) -> dict:
        rows = [[{"text": link["label"], "url": link["url"]}] for link in self.cfg["channel_links"]]
        rows.append([{"text": "✅ 我关注了，重新检测", "callback_data": "gate:check"}])
        return {"inline_keyboard": rows}

    def model_keyboard(self, current_id: str) -> dict:
        rows = []
        for idx, spec in enumerate(self.cfg["models"]):
            mark = "✅ " if spec["id"] == current_id else ""
            vision = " 🖼" if spec["vision"] else ""
            rows.append([{"text": f"{mark}{spec['label']}{vision}", "callback_data": f"mdl:{idx}"}])
        return {"inline_keyboard": rows}

    # ---------- 发送 ----------
    def send_md(self, chat_id: int, markdown_text: str) -> None:
        for chunk in split_markdown(markdown_text, 3500):
            try:
                self.tg.send(chat_id, md_to_html(chunk), parse_mode="HTML")
            except TgError:
                self.tg.send(chat_id, chunk)

    def finalize(self, chat_id: int, message_id: int, answer: str) -> None:
        chunks = split_markdown(answer, 3500)
        if not chunks:
            self.tg.edit(chat_id, message_id, "（没有内容，换个问法试试）")
            return
        if not self.tg.edit(chat_id, message_id, md_to_html(chunks[0]), parse_mode="HTML"):
            self.tg.edit(chat_id, message_id, chunks[0])
        for chunk in chunks[1:]:
            try:
                self.tg.send(chat_id, md_to_html(chunk), parse_mode="HTML")
            except TgError:
                self.tg.send(chat_id, chunk)

    # ---------- 命令 ----------
    def cmd_start(self, message: dict, args: str) -> None:
        chat_id = message["chat"]["id"]
        uid = message["from"]["id"]
        self.store.touch_user(uid, message["from"].get("username"), message["from"].get("first_name"))
        missing = self.gate.check(self.tg, uid, use_cache=False)
        if missing:
            self.tg.send(
                chat_id,
                "先关注下面的频道才能使用 👇\n关注后点「我关注了」。",
                reply_markup=self.gate_keyboard(),
            )
            return
        text = WELCOME
        if args:
            text = f"<b>Zaka AI</b>\n\n收到邀请码 <code>{args[:32]}</code>，直接问我问题就行。"
        self.tg.send(chat_id, text, parse_mode="HTML")

    def cmd_model(self, message: dict) -> None:
        chat_id = message["chat"]["id"]
        current = self.resolve_model(message["from"]["id"])
        self.tg.send(
            chat_id,
            f"当前模型：<b>{current['label']}</b>\n🖼 = 支持图片输入",
            parse_mode="HTML",
            reply_markup=self.model_keyboard(current["id"]),
        )

    # ---------- 回调 ----------
    def on_callback(self, cq: dict) -> None:
        data = cq.get("data", "")
        uid = cq["from"]["id"]
        message = cq.get("message") or {}
        chat_id = message.get("chat", {}).get("id")
        message_id = message.get("message_id")

        if data == "gate:check":
            self.gate.invalidate(uid)
            missing = self.gate.check(self.tg, uid, use_cache=False)
            if missing:
                self.tg.api(
                    "answerCallbackQuery",
                    callback_query_id=cq["id"],
                    text="还没检测到关注，稍等几秒再点一次。",
                    show_alert=True,
                )
                return
            self.tg.api("answerCallbackQuery", callback_query_id=cq["id"], text="通过 ✅")
            if chat_id and message_id:
                self.tg.edit(chat_id, message_id, WELCOME, parse_mode="HTML")
            return

        if data.startswith("mdl:"):
            raw = data[4:]
            if not raw.isdigit() or int(raw) >= len(self.cfg["models"]):
                self.tg.api(
                    "answerCallbackQuery",
                    callback_query_id=cq["id"],
                    text="模型列表已更新，重新 /model 一下",
                    show_alert=True,
                )
                return
            spec = self.cfg["models"][int(raw)]
            self.store.set_model(uid, spec["id"])
            self.tg.api("answerCallbackQuery", callback_query_id=cq["id"], text=f"已切换到 {spec['label']}")
            if chat_id and message_id:
                self.tg.edit(
                    chat_id,
                    message_id,
                    f"当前模型：<b>{spec['label']}</b>\n🖼 = 支持图片输入",
                    parse_mode="HTML",
                    reply_markup=self.model_keyboard(spec["id"]),
                )
            return

        self.tg.api("answerCallbackQuery", callback_query_id=cq["id"])

    # ---------- 对话 ----------
    def handle_turn(self, message: dict, prompt: str, images: list[bytes]) -> None:
        chat_id = message["chat"]["id"]
        uid = message["from"]["id"]

        if self.gate.check(self.tg, uid):
            self.tg.send(chat_id, "先关注下面的频道才能继续用 👇", reply_markup=self.gate_keyboard())
            return

        allowed, why = self.limiter.allow(uid)
        if not allowed:
            self.tg.send(chat_id, why)
            return

        spec = self.resolve_model(uid)
        if images and not spec["vision"]:
            labels = "、".join(m["label"] for m in self.cfg["models"] if m["vision"]) or "（当前没有配置视觉模型）"
            self.tg.send(chat_id, f"{spec['label']} 不支持图片输入。\n用 /model 换成：{labels}")
            return

        with self.user_lock(uid):
            history = self.store.recent(uid, self.cfg["context_messages"])
            trimmed: list[dict] = []
            used = 0
            for item in reversed(history):
                cost = len(item["content"]) + 8
                if used + cost > self.cfg["context_chars"] and trimmed:
                    break
                trimmed.append(item)
                used += cost
            trimmed.reverse()

            stored = prompt if not images else f"[图片x{len(images)}] {prompt}".strip()
            self.store.add_message(uid, "user", stored)

            messages = build_messages(self.cfg, trimmed, prompt, images)

            self.tg.typing(chat_id)
            try:
                placeholder = self.tg.send(chat_id, "🤔 思考中…")
            except TgError as exc:
                print(f"[turn] 发占位消息失败：{exc}", flush=True)
                return
            message_id = placeholder["message_id"]

            try:
                if self.cfg["stream"]:
                    answer = self.stream_into(chat_id, message_id, spec, messages)
                    if not answer.strip():
                        answer = llm_once(spec, messages)
                else:
                    answer = llm_once(spec, messages)
            except LLMError as exc:
                self.store.clear(uid)
                self.tg.edit(chat_id, message_id, f"出错了：{exc}")
                return
            except Exception:  # noqa: BLE001
                traceback.print_exc()
                self.tg.edit(chat_id, message_id, "内部错误，看一下服务端日志。")
                return

            answer = self.apply_replace(answer)
            self.finalize(chat_id, message_id, answer.strip())

            if answer.strip():
                self.store.add_message(uid, "assistant", answer.strip())
                self.store.bump_usage(uid, approx_tokens(prompt) + approx_tokens(answer))
                self.store.trim(uid, self.cfg["context_messages"] * 4)

    def stream_into(self, chat_id: int, message_id: int, spec: dict, messages: list[dict]) -> str:
        buf = ""
        shown = ""
        last_edit = 0.0
        interval = self.cfg["stream_interval"]
        for piece in llm_stream(spec, messages):
            buf += piece
            now = time.monotonic()
            if now - last_edit < interval:
                continue
            preview = self.apply_replace(strip_markdown(buf))
            if len(preview) > 3700:
                preview = "…" + preview[-3699:]
            if not preview or preview == shown:
                continue
            if self.tg.edit(chat_id, message_id, preview + " ▌"):
                shown = preview
            last_edit = time.monotonic()
        return buf

    # ---------- 消息分发 ----------
    def parse_command(self, text: str) -> tuple[str | None, str]:
        if not text.startswith("/"):
            return None, ""
        head, _, rest = text.partition(" ")
        name = head[1:]
        if "@" in name:
            name, _, target = name.partition("@")
            if target.lower() != self.tg.username.lower():
                return None, ""
        return name.lower(), rest.strip()

    def should_answer(self, message: dict, text: str) -> bool:
        if message["chat"]["type"] == "private":
            return True
        mode = self.cfg["group_mode"]
        if mode == "all":
            return True
        replied = message.get("reply_to_message") or {}
        author = replied.get("from") or {}
        replies_to_bot = bool(author.get("is_bot") and author.get("username") == self.tg.username)
        mentioned = bool(self.tg.username and f"@{self.tg.username.lower()}" in text.lower())
        if mode == "reply":
            return replies_to_bot
        return replies_to_bot or mentioned

    def on_message(self, message: dict) -> None:
        user = message.get("from") or {}
        uid = user.get("id")
        if not uid:
            return
        chat_id = message["chat"]["id"]
        text = message.get("text") or message.get("caption") or ""
        self.store.touch_user(uid, user.get("username"), user.get("first_name"))

        cmd, args = self.parse_command(text)
        if cmd:
            if cmd == "start":
                self.cmd_start(message, args)
            elif cmd == "help":
                self.tg.send(chat_id, HELP, parse_mode="HTML")
            elif cmd == "reset":
                removed = self.store.clear(uid)
                self.tg.send(chat_id, f"上下文已清空（删了 {removed} 条记录），重新开始吧。")
            elif cmd == "model":
                self.cmd_model(message)
            elif cmd == "stats":
                if uid not in self.cfg["admins"]:
                    self.tg.send(chat_id, "这条命令只有管理员能用。")
                    return
                s = self.store.stats()
                self.tg.send(
                    chat_id,
                    f"<b>运行统计</b>\n用户总数：{s['users']}\n24h 活跃：{s['today']}\n"
                    f"历史消息：{s['messages']}\n累计 token：{s['tokens']}",
                    parse_mode="HTML",
                )
            elif cmd == "broadcast":
                if uid not in self.cfg["admins"]:
                    self.tg.send(chat_id, "这条命令只有管理员能用。")
                    return
                if not args:
                    self.tg.send(chat_id, "用法：/broadcast 要群发的文字")
                    return
                sent = failed = 0
                for target in self.store.all_uids():
                    try:
                        self.tg.send(target, args)
                        sent += 1
                    except TgError:
                        failed += 1
                    time.sleep(0.05)
                self.tg.send(chat_id, f"群发完成：成功 {sent}，失败 {failed}")
            return

        if message.get("photo"):
            if not self.should_answer(message, text):
                return
            photo = message["photo"][-1]
            try:
                blob = self.tg.download_file(photo["file_id"])
            except TgError as exc:
                self.tg.send(chat_id, f"下载图片失败：{exc}")
                return
            self.handle_turn(message, text or "描述这张图，并把图里的文字全部提取出来。", [blob])
            return

        if not text.strip():
            if message["chat"]["type"] == "private":
                self.tg.send(chat_id, "目前只支持文字和图片。文件、语音这类先转成文字发我。")
            return

        if not self.should_answer(message, text):
            return

        prompt = text.strip()
        if prompt.startswith("@" + self.tg.username):
            prompt = prompt[len("@" + self.tg.username):].strip()
        if not prompt:
            return
        self.handle_turn(message, prompt, [])

    # ---------- 主循环 ----------
    def poll(self, once: bool = False) -> None:
        me = self.tg.me()
        try:
            self.tg.api("deleteWebhook", drop_pending_updates=False)
        except TgError as exc:
            print(f"[poll] 清理旧 webhook 失败（不影响 polling）：{exc}", flush=True)
        print(
            f"启动 {me.get('first_name')} (@{self.tg.username})，"
            f"模型 {len(self.cfg['models'])} 个，门禁 {self.cfg['require_channels'] or '关闭'}",
            flush=True,
        )
        offset = 0
        while True:
            try:
                updates = self.tg.api(
                    "getUpdates",
                    http_timeout=60.0,
                    offset=offset,
                    timeout=30,
                    allowed_updates=["message", "callback_query"],
                )
            except TgError as exc:
                print(f"[poll] {exc}，3 秒后重试", flush=True)
                time.sleep(3)
                if once:
                    return
                continue
            except Exception as exc:  # noqa: BLE001
                print(f"[poll] 意外错误 {exc}，3 秒后重试", flush=True)
                time.sleep(3)
                if once:
                    return
                continue

            if once:
                updates = updates or []
            for update in updates or []:
                offset = max(offset, int(update["update_id"]) + 1)
                try:
                    if "message" in update:
                        self.on_message(update["message"])
                    elif "callback_query" in update:
                        self.on_callback(update["callback_query"])
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
            if once:
                return


def main() -> int:
    try:
        cfg = build_config()
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2
    bot = Bot(cfg)
    once = os.environ.get("ONCE") == "1" or "--once" in sys.argv
    try:
        bot.poll(once=once)
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
