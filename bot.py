"""Zaka AI 同款 Telegram 机器人 —— 主程序。

功能：无限对话 / 上下文记忆 / 频道订阅门禁 / 多模型切换 / 流式输出 /
     图片理解 / 限流 / 群组 @ 触发 / 管理统计。
"""
from __future__ import annotations

import asyncio
import io
import logging
import time
from collections import defaultdict
from dataclasses import dataclass

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction, ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from config import CFG, Config
from db import Store
from gate import RateLimiter, SubscriptionGate
from llm import ImagePart, LLMClient, LLMError
from utils import approx_tokens, md_to_html, split_markdown, strip_markdown

log = logging.getLogger("zaka")
router = Router()


@dataclass
class Deps:
    cfg: Config
    store: Store
    llm: LLMClient
    gate: SubscriptionGate
    limiter: RateLimiter
    bot_username: str = ""
    locks: dict[int, asyncio.Lock] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.locks is None:
            self.locks = defaultdict(asyncio.Lock)

    def lock(self, uid: int) -> asyncio.Lock:
        return self.locks[uid]


# --------------------------------------------------------------------------
# 小工具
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
    "· 直接发文字：聊天、写代码、翻译、总结、算命都行\n"
    "· 发图片：看图、OCR、分析截图（需要视觉模型，/model 里挑）\n"
    "· 上下文自动记住最近几轮，/reset 清空\n"
    "· 群里把我加成管理员，@我 或者回复我的消息才会回答\n\n"
    "<b>命令</b>\n"
    "/start  开始\n"
    "/reset  清空上下文\n"
    "/model  换模型\n"
    "/help   这条说明"
)


def _subscribe_keyboard(deps: Deps) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=link.label, url=link.url)] for link in deps.cfg.channel_links]
    rows.append([InlineKeyboardButton(text="✅ 我关注了，重新检测", callback_data="gate:check")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _model_keyboard(deps: Deps, current_id: str) -> InlineKeyboardMarkup:
    rows = []
    for idx, spec in enumerate(deps.cfg.models):
        mark = "✅ " if spec.id == current_id else ""
        vision = " 🖼" if spec.vision else ""
        rows.append(
            [InlineKeyboardButton(text=f"{mark}{spec.label}{vision}", callback_data=f"mdl:{idx}")]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _resolve_model(deps: Deps, uid: int):
    saved = await deps.store.get_model(uid)
    if saved:
        spec = deps.cfg.model_by_id(saved)
        if spec is not None:
            return spec
    return deps.cfg.fallback_model()


def _should_answer(message: Message, bot_username: str, mode: str) -> bool:
    if message.chat.type == ChatType.PRIVATE:
        return True
    if mode == "all":
        return True
    replied = message.reply_to_message
    replies_to_bot = bool(
        replied and replied.from_user and replied.from_user.is_bot and replied.from_user.username == bot_username
    )
    mentioned = bool(
        bot_username
        and bot_username.lower() in ((message.text or message.caption or "").lower())
    )
    if mode == "reply":
        return replies_to_bot
    return replies_to_bot or mentioned


async def _safe_edit(bot: Bot, chat_id: int, message_id: int, text: str, parse_mode: str | None) -> bool:
    try:
        await bot.edit_message_text(
            text=text, chat_id=chat_id, message_id=message_id, parse_mode=parse_mode
        )
        return True
    except TelegramRetryAfter as exc:
        await asyncio.sleep(exc.retry_after)
        try:
            await bot.edit_message_text(
                text=text, chat_id=chat_id, message_id=message_id, parse_mode=parse_mode
            )
            return True
        except TelegramBadRequest:
            return False
    except TelegramBadRequest:
        return False


async def _send_chunked(bot: Bot, chat_id: int, markdown_text: str) -> None:
    for chunk in split_markdown(markdown_text, 3500):
        html_text = md_to_html(chunk)
        try:
            await bot.send_message(chat_id=chat_id, text=html_text, parse_mode=ParseMode.HTML)
        except TelegramBadRequest:
            await bot.send_message(chat_id=chat_id, text=chunk, parse_mode=None)


async def _finalize(bot: Bot, chat_id: int, message_id: int, answer: str) -> None:
    chunks = split_markdown(answer, 3500)
    if not chunks:
        await _safe_edit(bot, chat_id, message_id, "（没有内容，换个问法试试）", None)
        return
    ok = await _safe_edit(bot, chat_id, message_id, md_to_html(chunks[0]), ParseMode.HTML)
    if not ok:
        await _safe_edit(bot, chat_id, message_id, chunks[0], None)
    for chunk in chunks[1:]:
        try:
            await bot.send_message(chat_id=chat_id, text=md_to_html(chunk), parse_mode=ParseMode.HTML)
        except TelegramBadRequest:
            await bot.send_message(chat_id=chat_id, text=chunk, parse_mode=None)


async def _stream_answer(
    bot: Bot,
    deps: Deps,
    chat_id: int,
    message_id: int,
    spec,
    messages,
) -> str:
    buf = ""
    shown = ""
    last_edit = 0.0
    interval = deps.cfg.stream_interval
    async for piece in deps.llm.stream(spec, messages):
        buf += piece
        now = time.monotonic()
        if now - last_edit < interval:
            continue
        preview = strip_markdown(buf)
        if len(preview) > 3700:
            preview = "…" + preview[-3699:]
        if not preview or preview == shown:
            continue
        try:
            await bot.edit_message_text(
                text=preview + " ▌", chat_id=chat_id, message_id=message_id, parse_mode=None
            )
            shown = preview
            last_edit = time.monotonic()
        except TelegramRetryAfter as exc:
            last_edit = time.monotonic() + exc.retry_after
        except TelegramBadRequest:
            last_edit = now
    return buf


# --------------------------------------------------------------------------
# 命令
# --------------------------------------------------------------------------
@router.message(CommandStart())
async def cmd_start(message: Message, deps: Deps, command: CommandObject) -> None:
    if message.from_user is None:
        return
    await deps.store.touch_user(
        message.from_user.id, message.from_user.username, message.from_user.first_name
    )
    missing = await deps.gate.check(message.bot, message.from_user.id, use_cache=False)
    if missing:
        await message.answer(
            "先关注下面的频道才能使用 👇\n关注后点「我关注了」。",
            reply_markup=_subscribe_keyboard(deps),
            parse_mode=None,
        )
        return

    payload = (command.args or "").strip()
    if payload:
        text = f"<b>Zaka AI</b>\n\n收到邀请码 <code>{payload[:32]}</code>，直接问我问题就行。"
    else:
        text = WELCOME
    await message.answer(text, parse_mode=ParseMode.HTML)


@router.message(Command("help"))
async def cmd_help(message: Message, deps: Deps) -> None:
    await message.answer(HELP, parse_mode=ParseMode.HTML)


@router.message(Command("reset"))
async def cmd_reset(message: Message, deps: Deps) -> None:
    if message.from_user is None:
        return
    removed = await deps.store.clear(message.from_user.id)
    await message.answer(f"上下文已清空（删了 {removed} 条记录），重新开始吧。", parse_mode=None)


@router.message(Command("model"))
async def cmd_model(message: Message, deps: Deps) -> None:
    if message.from_user is None:
        return
    current = await _resolve_model(deps, message.from_user.id)
    await message.answer(
        f"当前模型：<b>{current.label}</b>\n🖼 = 支持图片输入",
        parse_mode=ParseMode.HTML,
        reply_markup=_model_keyboard(deps, current.id),
    )


@router.message(Command("stats"))
async def cmd_stats(message: Message, deps: Deps) -> None:
    if message.from_user is None:
        return
    if message.from_user.id not in deps.cfg.admin_ids:
        await message.answer("这条命令只有管理员能用。", parse_mode=None)
        return
    stats = await deps.store.stats()
    lines = [
        "<b>运行统计</b>",
        f"用户总数：{stats['users']}",
        f"24h 活跃：{stats['today_users']}",
        f"历史消息：{stats['messages']}",
        f"累计 token：{stats['tokens']}",
        f"模型：{', '.join(m.label for m in deps.cfg.models)}",
        f"频道门禁：{', '.join(deps.cfg.require_channels) or '关闭'}",
    ]
    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML)


@router.message(Command("broadcast"))
async def cmd_broadcast(message: Message, deps: Deps, command: CommandObject) -> None:
    if message.from_user is None:
        return
    if message.from_user.id not in deps.cfg.admin_ids:
        await message.answer("这条命令只有管理员能用。", parse_mode=None)
        return
    text = (command.args or "").strip()
    if not text:
        await message.answer("用法：/broadcast 要群发的文字", parse_mode=None)
        return
    uids = await deps.store.all_uids()
    sent = failed = 0
    for uid in uids:
        try:
            await message.bot.send_message(chat_id=uid, text=text, parse_mode=None)
            sent += 1
        except Exception:  # noqa: BLE001
            failed += 1
        await asyncio.sleep(0.05)
    await message.answer(f"群发完成：成功 {sent}，失败 {failed}", parse_mode=None)


# --------------------------------------------------------------------------
# 回调
# --------------------------------------------------------------------------
@router.callback_query(F.data == "gate:check")
async def cb_gate_check(callback: CallbackQuery, deps: Deps) -> None:
    deps.gate.invalidate(callback.from_user.id)
    missing = await deps.gate.check(callback.bot, callback.from_user.id, use_cache=False)
    if missing:
        await callback.answer("还没检测到关注，稍等几秒再点一次。", show_alert=True)
        return
    await callback.answer("通过 ✅")
    try:
        await callback.message.edit_text(WELCOME, parse_mode=ParseMode.HTML)
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("mdl:"))
async def cb_model(callback: CallbackQuery, deps: Deps) -> None:
    raw = (callback.data or "").split(":", 1)[1]
    if not raw.isdigit():
        await callback.answer("按钮数据坏了", show_alert=True)
        return
    idx = int(raw)
    if idx >= len(deps.cfg.models):
        await callback.answer("模型列表已更新，重新 /model 一下", show_alert=True)
        return
    spec = deps.cfg.models[idx]
    await deps.store.set_model(callback.from_user.id, spec.id)
    await callback.answer(f"已切换到 {spec.label}")
    try:
        await callback.message.edit_text(
            f"当前模型：<b>{spec.label}</b>\n🖼 = 支持图片输入",
            parse_mode=ParseMode.HTML,
            reply_markup=_model_keyboard(deps, spec.id),
        )
    except TelegramBadRequest:
        pass


# --------------------------------------------------------------------------
# 对话主流程
# --------------------------------------------------------------------------
async def _handle_turn(
    message: Message,
    deps: Deps,
    prompt: str,
    images: list[ImagePart],
) -> None:
    user = message.from_user
    assert user is not None
    uid = user.id

    missing = await deps.gate.check(message.bot, uid)
    if missing:
        await message.reply(
            "先关注下面的频道才能继续用 👇",
            reply_markup=_subscribe_keyboard(deps),
            parse_mode=None,
        )
        return

    allowed, why = deps.limiter.allow(uid)
    if not allowed:
        await message.reply(why, parse_mode=None)
        return

    spec = await _resolve_model(deps, uid)
    if images and not spec.vision:
        vision_labels = "、".join(m.label for m in deps.cfg.models if m.vision) or "（当前没有配置视觉模型）"
        await message.reply(
            f"{spec.label} 不支持图片输入。\n用 /model 换成：{vision_labels}",
            parse_mode=None,
        )
        return

    async with deps.lock(uid):
        history = await deps.store.recent(uid, deps.cfg.context_messages)
        budget = deps.cfg.context_chars
        trimmed: list[dict[str, str]] = []
        used = 0
        for item in reversed(history):
            cost = len(item["content"]) + 8
            if used + cost > budget and trimmed:
                break
            trimmed.append(item)
            used += cost
        trimmed.reverse()

        stored_text = prompt if not images else f"[图片x{len(images)}] {prompt}".strip()
        await deps.store.add_message(uid, "user", stored_text)

        messages = deps.llm.build_messages(trimmed, prompt, images or None)

        placeholder = await message.reply("🤔 思考中…", parse_mode=None)

        try:
            await message.bot.send_chat_action(message.chat.id, ChatAction.TYPING)
            if deps.cfg.stream:
                answer = await _stream_answer(
                    message.bot, deps, message.chat.id, placeholder.message_id, spec, messages
                )
                if not answer.strip():
                    answer = await deps.llm.complete(spec, messages)
                await _finalize(message.bot, message.chat.id, placeholder.message_id, answer.strip())
            else:
                answer = await deps.llm.complete(spec, messages)
                await _finalize(message.bot, message.chat.id, placeholder.message_id, answer.strip())
        except LLMError as exc:
            await deps.store.clear(uid)
            await _safe_edit(message.bot, message.chat.id, placeholder.message_id, f"出错了：{exc}", None)
            return
        except Exception as exc:  # noqa: BLE001
            log.exception("对话失败")
            await _safe_edit(
                message.bot, message.chat.id, placeholder.message_id, f"内部错误：{exc}", None
            )
            return

        if answer.strip():
            await deps.store.add_message(uid, "assistant", answer.strip())
            await deps.store.bump_usage(uid, approx_tokens(prompt) + approx_tokens(answer))
            await deps.store.trim(uid, deps.cfg.context_messages * 4)


@router.message(F.photo)
async def on_photo(message: Message, deps: Deps) -> None:
    if message.from_user is None or message.bot is None:
        return
    if not _should_answer(message, deps.bot_username, deps.cfg.group_mode):
        return
    await deps.store.touch_user(message.from_user.id, message.from_user.username, message.from_user.first_name)
    photo = message.photo[-1]
    buf = io.BytesIO()
    await message.bot.download(photo, destination=buf)
    images = [ImagePart(data=buf.getvalue(), mime="image/jpeg")]
    prompt = (message.caption or "").strip() or "描述这张图，并把图里的文字全部提取出来。"
    await _handle_turn(message, deps, prompt, images)


@router.message(F.text & ~F.text.startswith("/"))
async def on_text(message: Message, deps: Deps) -> None:
    if message.from_user is None:
        return
    if not _should_answer(message, deps.bot_username, deps.cfg.group_mode):
        return
    await deps.store.touch_user(message.from_user.id, message.from_user.username, message.from_user.first_name)
    text = (message.text or "").strip()
    if not text:
        return
    if text.startswith("@" + deps.bot_username):
        text = text[len("@" + deps.bot_username) :].strip()
    if not text:
        return
    await _handle_turn(message, deps, text, [])


@router.message()
async def on_other(message: Message, deps: Deps) -> None:
    """兜底：贴纸 / 文件 / 语音 / 未知命令。"""
    if message.chat.type != ChatType.PRIVATE:
        return
    if message.from_user is None:
        return
    if message.text and message.text.startswith("/"):
        await message.answer("没有这个命令，用 /help 看能用的。", parse_mode=None)
        return
    await message.answer(
        "目前只支持文字和图片。文件、语音这类先转成文字发我。", parse_mode=None
    )


# --------------------------------------------------------------------------
# 启动
# --------------------------------------------------------------------------
async def main() -> None:
    logging.basicConfig(
        level=getattr(logging, CFG.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s | %(message)s",
    )
    for noisy in ("aiogram.event", "httpx", "openai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    store = Store(CFG.db_path)
    await store.open()

    bot = Bot(token=CFG.bot_token, default=DefaultBotProperties(parse_mode=None))
    gate = SubscriptionGate(CFG)
    limiter = RateLimiter(CFG.rate_per_min, CFG.rate_cooldown)
    llm = LLMClient(CFG)
    deps = Deps(cfg=CFG, store=store, llm=llm, gate=gate, limiter=limiter)

    me = await bot.get_me()
    deps.bot_username = me.username or ""

    await bot.set_my_commands(
        [
            BotCommand(command="start", description="开始 / 重置引导"),
            BotCommand(command="reset", description="清空对话上下文"),
            BotCommand(command="model", description="切换模型"),
            BotCommand(command="help", description="使用说明"),
        ]
    )

    dp = Dispatcher(deps=deps)
    dp.include_router(router)

    log.info("启动 %s (@%s)，模型 %d 个，门禁 %s",
             me.first_name, deps.bot_username, len(CFG.models),
             CFG.require_channels or "关闭")

    try:
        await bot.delete_webhook(drop_pending_updates=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("清理 webhook 失败（不影响 polling）：%s", exc)
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await llm.close()
        await store.close()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
