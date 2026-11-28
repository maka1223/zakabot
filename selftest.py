"""离线自检：不连 Telegram、不花 token，验证文本转换 / 配置解析 / 数据库 / 限流。

用法： python selftest.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ["BOT_TOKEN"] = "123456789:AAselfTESTtoken"
os.environ["ADMIN_IDS"] = "42"
os.environ["REQUIRE_CHANNELS"] = "@zaka"
os.environ["CHANNEL_LINKS"] = "Zaka 频道|https://t.me/zaka"
os.environ["MODELS"] = json.dumps(
    [
        {
            "id": "t1",
            "label": "Test One",
            "model": "deepseek-chat",
            "base_url": "https://api.deepseek.com/v1",
            "api_key_env": "FAKE_KEY_A",
            "vision": False,
        },
        {
            "id": "t2",
            "label": "Test Two",
            "model": "google/gemini-2.0-flash-001",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_env": "FAKE_KEY_B",
            "vision": True,
        },
    ]
)
os.environ["FAKE_KEY_A"] = "sk-fake-a"
os.environ["FAKE_KEY_B"] = "sk-fake-b"
os.environ["STREAM"] = "true"

from config import CFG  # noqa: E402
from db import Store  # noqa: E402
from gate import RateLimiter, SubscriptionGate  # noqa: E402
from llm import ImagePart, LLMClient  # noqa: E402
from utils import md_to_html, split_markdown, strip_markdown  # noqa: E402

FAILS: list[str] = []


def check(name: str, got, want) -> None:
    if got == want:
        print(f"  ok   {name}")
    else:
        FAILS.append(name)
        print(f"  FAIL {name}\n       got : {got!r}\n       want: {want!r}")


def check_true(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  ok   {name}")
    else:
        FAILS.append(name)
        print(f"  FAIL {name} {detail}")


def test_utils() -> None:
    print("[utils]")
    check("bold", md_to_html("**粗体**"), "<b>粗体</b>")
    check("italic", md_to_html("*斜体*"), "<i>斜体</i>")
    check("strike", md_to_html("~~删~~"), "<s>删</s>")
    check("inline code", md_to_html("用 `pip install x` 装"), "用 <code>pip install x</code> 装")
    check(
        "code block",
        md_to_html("```python\nprint(1 < 2)\n```"),
        '<pre><code class="language-python">print(1 &lt; 2)</code></pre>',
    )
    check("escape", md_to_html("a < b & c"), "a &lt; b &amp; c")
    check(
        "link",
        md_to_html("[点我](https://t.me/zaka)"),
        '<a href="https://t.me/zaka">点我</a>',
    )
    check("heading", md_to_html("## 标题"), "<b>标题</b>")
    check("bullet", md_to_html("- 项目"), "• 项目")
    check("plain", strip_markdown("**加粗**和`代码`"), "加粗和代码")

    long_text = "\n".join(f"第{i}行 " + "x" * 80 for i in range(200))
    chunks = split_markdown(long_text, 3500)
    check_true("split 每片不超长", all(len(c) <= 3600 for c in chunks), f"max={max(len(c) for c in chunks)}")
    check_true("split 内容不丢", sum(len(c) for c in chunks) >= len(long_text) - 50)

    fenced = "```python\n" + "\n".join("line " + "y" * 60 for _ in range(120)) + "\n```"
    fchunks = split_markdown(fenced, 3500)
    check_true("代码块每片围栏成对", all(c.count("```") % 2 == 0 for c in fchunks))


def test_config() -> None:
    print("[config]")
    check("模型数量", len(CFG.models), 2)
    check("默认模型", CFG.fallback_model().id, "t1")
    check("视觉标记", CFG.model_by_id("t2").vision, True)
    check("门禁频道", CFG.require_channels, ["@zaka"])
    check("管理员", sorted(CFG.admin_ids), [42])
    check("群组模式", CFG.group_mode, "mention")
    check_true("数据库目录已建", CFG.db_path.parent.exists(), str(CFG.db_path))


async def test_store() -> None:
    print("[db]")
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "t.db")
        await store.open()
        await store.touch_user(7, "bob", "Bob")
        await store.add_message(7, "user", "你好")
        await store.add_message(7, "assistant", "你好，有什么可以帮你")
        msgs = await store.recent(7, 10)
        check("历史条数", len(msgs), 2)
        check("历史顺序", msgs[0]["role"], "user")
        await store.set_model(7, "t2")
        check("模型记忆", await store.get_model(7), "t2")
        await store.bump_usage(7, 15)
        stats = await store.stats()
        check("用户数", stats["users"], 1)
        check("token 累计", stats["tokens"], 15)
        for i in range(30):
            await store.add_message(7, "user", f"m{i}")
        await store.trim(7, 10)
        check("裁剪后条数", len(await store.recent(7, 100)), 10)
        removed = await store.clear(7)
        check_true("清空返回条数", removed > 0, str(removed))
        await store.close()


def test_gate_and_llm() -> None:
    print("[gate / llm]")
    lim = RateLimiter(per_min=3, cooldown=0.0)
    oks = [lim.allow(1)[0] for _ in range(4)]
    check("限流第4条被拒", oks, [True, True, True, False])
    lim2 = RateLimiter(per_min=100, cooldown=5.0)
    lim2.allow(2)
    check("冷却生效", lim2.allow(2)[0], False)

    gate = SubscriptionGate(CFG)
    check_true("门禁开启", gate.enabled)

    llm = LLMClient(CFG)
    built = llm.build_messages(
        [{"role": "user", "content": "早上好"}, {"role": "assistant", "content": "早"}],
        "现在几点",
        [ImagePart(data=b"\xff\xd8\xff", mime="image/jpeg")],
    )
    check("消息数", len(built), 4)
    check("首条是 system", built[0]["role"], "system")
    parts = built[-1]["content"]
    check_true("图片以 data url 传递", isinstance(parts, list) and parts[-1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))

    plain = llm.build_messages([], "纯文本")
    check("无图时 content 是字符串", isinstance(plain[-1]["content"], str), True)


async def main() -> int:
    test_utils()
    test_config()
    await test_store()
    test_gate_and_llm()
    print()
    if FAILS:
        print(f"失败 {len(FAILS)} 项：{', '.join(FAILS)}")
        return 1
    print("全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
