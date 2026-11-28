"""频道订阅门禁 + 每用户限流。"""
from __future__ import annotations

import time
from collections import deque

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from config import Config

CACHE_TTL = 300.0  # 订阅状态缓存 5 分钟，避免每次提问都打一次 API


class SubscriptionGate:
    """校验用户是否关注了指定频道；bot 无管理权限时放行并记日志。"""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._cache: dict[tuple[int, str], tuple[bool, float]] = {}
        self._denied: int = 0

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.require_channels)

    async def check(self, bot: Bot, uid: int, use_cache: bool = True) -> list[str]:
        """返回未订阅的频道列表；空列表表示全部通过。"""
        if not self.enabled:
            return []

        now = time.monotonic()
        missing: list[str] = []
        for channel in self.cfg.require_channels:
            key = (uid, channel)
            cached = self._cache.get(key)
            if use_cache and cached and now - cached[1] < CACHE_TTL:
                if not cached[0]:
                    missing.append(channel)
                continue

            ok = True
            try:
                member = await bot.get_chat_member(chat_id=channel, user_id=uid)
                raw_status = getattr(member, "status", "")
                status = str(getattr(raw_status, "value", raw_status)).lower()
                if "." in status:
                    status = status.rsplit(".", 1)[-1]
                ok = status in {"creator", "administrator", "member"}
            except (TelegramBadRequest, TelegramForbiddenError):
                # bot 不是频道管理员 / 频道 id 写错 —— 不拦用户，只提示运维
                self._denied += 1
                if self._denied % 20 == 1:
                    print(
                        f"[gate] 无法校验 {channel}，请把 bot 设为该频道管理员；本次已放行",
                        flush=True,
                    )
                ok = True

            self._cache[key] = (ok, now)
            if not ok:
                missing.append(channel)
        return missing

    def invalidate(self, uid: int) -> None:
        for key in [k for k in self._cache if k[0] == uid]:
            self._cache.pop(key, None)


class RateLimiter:
    """滑动窗口：每分钟 N 条 + 两次之间最小间隔。"""

    def __init__(self, per_min: int, cooldown: float) -> None:
        self.per_min = per_min
        self.cooldown = cooldown
        self._hits: dict[int, deque[float]] = {}
        self._last: dict[int, float] = {}

    def allow(self, uid: int) -> tuple[bool, str]:
        now = time.monotonic()
        last = self._last.get(uid, 0.0)
        if self.cooldown and now - last < self.cooldown:
            wait = self.cooldown - (now - last)
            return False, f"太快了，等 {wait:.1f} 秒再发"
        bucket = self._hits.setdefault(uid, deque())
        while bucket and now - bucket[0] > 60.0:
            bucket.popleft()
        if len(bucket) >= self.per_min:
            wait = 60.0 - (now - bucket[0])
            return False, f"每分钟最多 {self.per_min} 条，{wait:.0f} 秒后再试"
        bucket.append(now)
        self._last[uid] = now
        return True, ""
