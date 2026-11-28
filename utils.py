"""文本处理：Markdown -> Telegram HTML，长消息分片，token 粗估。"""
from __future__ import annotations

import html
import re

_CODE_BLOCK = re.compile(r"```([A-Za-z0-9_+\-.#]*)\r?\n?(.*?)```", re.S)
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)")
_BOLD_STAR = re.compile(r"\*\*(.+?)\*\*", re.S)
_BOLD_UNDER = re.compile(r"(?<![\w])__(.+?)__(?![\w])", re.S)
_ITALIC_STAR = re.compile(r"(?<!\*)\*(?!\s)([^*\n]+?)(?<!\s)\*(?!\*)")
_ITALIC_UNDER = re.compile(r"(?<![\w])_(?!\s)([^_\n]+?)(?<!\s)_(?![\w])")
_STRIKE = re.compile(r"~~(.+?)~~", re.S)
_HEADING = re.compile(r"^#{1,6}\s*(.+?)\s*$", re.M)
_HR = re.compile(r"^\s*(?:---+|\*\*\*+|___+)\s*$", re.M)
_BULLET = re.compile(r"^(\s*)[-*+]\s+", re.M)

_BLOCK_SLOT = "\x00{}\x00"
_INLINE_SLOT = "\x01{}\x01"


def md_to_html(text: str) -> str:
    """把常见 Markdown 转成 Telegram 支持的 HTML 子集（b/i/s/code/pre/a）。"""
    blocks: list[str] = []

    def stash_block(match: re.Match[str]) -> str:
        lang = match.group(1).strip()
        code = html.escape(match.group(2).rstrip("\n"))
        if lang:
            body = f'<pre><code class="language-{html.escape(lang)}">{code}</code></pre>'
        else:
            body = f"<pre>{code}</pre>"
        blocks.append(body)
        return _BLOCK_SLOT.format(len(blocks) - 1)

    text = _CODE_BLOCK.sub(stash_block, text)

    inlines: list[str] = []

    def stash_inline(match: re.Match[str]) -> str:
        inlines.append(f"<code>{html.escape(match.group(1))}</code>")
        return _INLINE_SLOT.format(len(inlines) - 1)

    text = _INLINE_CODE.sub(stash_inline, text)

    text = html.escape(text)

    def link_repl(match: re.Match[str]) -> str:
        label = match.group(1)
        url = match.group(2).replace('"', "&quot;")
        return f'<a href="{url}">{label}</a>'

    text = _LINK.sub(link_repl, text)
    text = _BOLD_STAR.sub(r"<b>\1</b>", text)
    text = _BOLD_UNDER.sub(r"<b>\1</b>", text)
    text = _STRIKE.sub(r"<s>\1</s>", text)
    text = _ITALIC_STAR.sub(r"<i>\1</i>", text)
    text = _ITALIC_UNDER.sub(r"<i>\1</i>", text)
    text = _HEADING.sub(r"<b>\1</b>", text)
    text = _HR.sub("──────────", text)
    text = _BULLET.sub(r"\1• ", text)

    text = re.sub(r"\x01(\d+)\x01", lambda m: inlines[int(m.group(1))], text)
    text = re.sub(r"\x00(\d+)\x00", lambda m: blocks[int(m.group(1))], text)
    return text


def strip_markdown(text: str) -> str:
    """流式预览用：去掉会干扰阅读的标记符号。"""
    text = _CODE_BLOCK.sub(lambda m: m.group(2), text)
    text = _INLINE_CODE.sub(lambda m: m.group(1), text)
    text = _LINK.sub(r"\1 (\2)", text)
    text = _BOLD_STAR.sub(r"\1", text)
    text = _BOLD_UNDER.sub(r"\1", text)
    text = _STRIKE.sub(r"\1", text)
    text = _HEADING.sub(r"\1", text)
    return text


def split_markdown(text: str, limit: int = 3500) -> list[str]:
    """按行切分，保证每片 <= limit，并把跨片的 ``` 代码块补全。"""
    text = text.strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    raw_chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        candidate_len = len(current) + len(line) + 1
        if candidate_len <= limit:
            current = f"{current}{line}\n"
            continue
        if current.strip():
            raw_chunks.append(current.rstrip("\n"))
        current = ""
        while len(line) > limit:
            raw_chunks.append(line[:limit])
            line = line[limit:]
        current = f"{line}\n"
    if current.strip():
        raw_chunks.append(current.rstrip("\n"))

    fixed: list[str] = []
    carry_open = False
    for chunk in raw_chunks:
        if carry_open:
            chunk = "```\n" + chunk
        fence_count = chunk.count("```")
        if fence_count % 2 == 1:
            chunk = chunk + "\n```"
            carry_open = True
        else:
            carry_open = False
        fixed.append(chunk)
    if carry_open:
        fixed[-1] = fixed[-1] + "\n```"
    return fixed


def approx_tokens(text: str) -> int:
    """粗估 token：中文 1 字≈1 token，英文 4 字符≈1 token。"""
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return cjk + other // 4 + 1


def clip(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"
