"""SQLite 存储：用户表、对话历史、用量统计。"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Iterable, Sequence

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    uid        INTEGER PRIMARY KEY,
    username   TEXT,
    first_name TEXT,
    model_id   TEXT,
    msg_count  INTEGER NOT NULL DEFAULT 0,
    tokens     INTEGER NOT NULL DEFAULT 0,
    first_seen INTEGER NOT NULL,
    last_seen  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS history (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    uid     INTEGER NOT NULL,
    role    TEXT    NOT NULL,
    content TEXT    NOT NULL,
    ts      INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_history_uid ON history(uid, id DESC);
"""


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._db: aiosqlite.Connection | None = None

    async def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self.path)
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute("PRAGMA synchronous=NORMAL")
        await self._db.executescript(SCHEMA)
        await self._db.commit()

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("Store 尚未 open()")
        return self._db

    # ---------- 用户 ----------
    async def touch_user(self, uid: int, username: str | None, first_name: str | None) -> None:
        now = int(time.time())
        await self.db.execute(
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
        await self.db.commit()

    async def get_model(self, uid: int) -> str | None:
        async with self.db.execute("SELECT model_id FROM users WHERE uid = ?", (uid,)) as cur:
            row = await cur.fetchone()
        return row["model_id"] if row and row["model_id"] else None

    async def set_model(self, uid: int, model_id: str) -> None:
        await self.db.execute(
            "UPDATE users SET model_id = ? WHERE uid = ?", (model_id, uid)
        )
        await self.db.commit()

    async def bump_usage(self, uid: int, tokens: int) -> None:
        await self.db.execute(
            "UPDATE users SET msg_count = msg_count + 1, tokens = tokens + ?, last_seen = ? WHERE uid = ?",
            (tokens, int(time.time()), uid),
        )
        await self.db.commit()

    # ---------- 历史 ----------
    async def add_message(self, uid: int, role: str, content: str) -> None:
        await self.db.execute(
            "INSERT INTO history (uid, role, content, ts) VALUES (?, ?, ?, ?)",
            (uid, role, content, int(time.time())),
        )
        await self.db.commit()

    async def recent(self, uid: int, limit: int) -> list[dict[str, str]]:
        async with self.db.execute(
            "SELECT role, content FROM history WHERE uid = ? ORDER BY id DESC LIMIT ?",
            (uid, limit),
        ) as cur:
            rows = await cur.fetchall()
        return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]

    async def clear(self, uid: int) -> int:
        cur = await self.db.execute("DELETE FROM history WHERE uid = ?", (uid,))
        await self.db.commit()
        return cur.rowcount or 0

    async def trim(self, uid: int, keep: int) -> None:
        await self.db.execute(
            """
            DELETE FROM history
            WHERE uid = ?
              AND id NOT IN (
                  SELECT id FROM history WHERE uid = ? ORDER BY id DESC LIMIT ?
              )
            """,
            (uid, uid, keep),
        )
        await self.db.commit()

    # ---------- 统计 ----------
    async def stats(self) -> dict[str, int]:
        out = {"users": 0, "messages": 0, "tokens": 0, "today_users": 0}
        async with self.db.execute("SELECT COUNT(*) AS c, COALESCE(SUM(tokens),0) AS t FROM users") as cur:
            row = await cur.fetchone()
            out["users"] = row["c"]
            out["tokens"] = row["t"]
        async with self.db.execute("SELECT COUNT(*) AS c FROM history") as cur:
            row = await cur.fetchone()
            out["messages"] = row["c"]
        day_start = int(time.time()) - 86400
        async with self.db.execute(
            "SELECT COUNT(*) AS c FROM users WHERE last_seen >= ?", (day_start,)
        ) as cur:
            row = await cur.fetchone()
            out["today_users"] = row["c"]
        return out

    async def all_uids(self) -> Sequence[int]:
        async with self.db.execute("SELECT uid FROM users") as cur:
            rows = await cur.fetchall()
        return [r["uid"] for r in rows]
